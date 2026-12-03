var app = getApp();
var ui = require('../../utils/ui');
var offlineSync = require('../../utils/offline-sync');
var posOffline = require('../../utils/pos-offline');
var TimeFormat = require('../../utils/time-format'); // QA2-15：UTC ISO → CST「MM-DD HH:mm」
var skinBehavior = require('../../utils/skin-behavior');
// P1 优化：展示层金额千分位（fmt.money）+ 价格异常判定（fmt.isAbnormalPrice）。
// 注意：结算/金额计算仍用下方本地 money()（四舍五入到分），fmt 只生成 *Text 展示字段。
var fmt = require('../../utils/format');
var haptic = require('../../utils/haptic');
var PaymentFeedback = require('../../utils/payment-feedback'); // N9-F1 收款确定性反馈
var WeightBarcode = require('../../utils/weight-barcode'); // N9 G3 生鲜称重计价码解析（纯函数）
var checkoutGuard = require('../../utils/checkout-guard'); // POS 开单防重与幂等锁
var marginCalc = require('../../utils/margin-calc'); // 标杆高价值功能：生鲜损耗与毛利保本测算器
var thermalPrinter = require('../../utils/thermal-printer'); // 58mm/80mm 蓝牙热敏小票打印驱动

// 金额四舍五入到分。加 Number.EPSILON 规避 JS 浮点边界值（1.005、2.675）被错位。
function money(value) {
  var n = Number(value || 0);
  return Math.round((n + Number.EPSILON) * 100) / 100;
}
function paymentLabel(method) {
  return { cash: '现金', wechat: '微信', alipay: '支付宝', card: '银行卡', credit: '赊账', combined: '组合支付' }[method] || method;
}
// 以「分」为整数单位比较金额，规避 0.01 容差累积导致的对账漂移。
function centEquals(a, b) { return Math.round((Number(a || 0) + Number.EPSILON) * 100) === Math.round((Number(b || 0) + Number.EPSILON) * 100); }
// 取 CST(UTC+8) 日的 yyyy-mm-dd。后端用 UTC 存储但日结按本地日界切分。
function cstToday() {
  var now = new Date();
  var cst = new Date(now.getTime() + 8 * 3600 * 1000);
  return cst.getUTCFullYear() + '-' + String(cst.getUTCMonth() + 1).padStart(2, '0') + '-' + String(cst.getUTCDate()).padStart(2, '0');
}
// 订单筛选用：CST 今日偏移 offsetDays 天的业务日（负数往前），与 cstToday 同口径换算。
function cstDateStr(offsetDays) {
  var now = new Date();
  var cst = new Date(now.getTime() + 8 * 3600 * 1000 + offsetDays * 86400000);
  return cst.getUTCFullYear() + '-' + String(cst.getUTCMonth() + 1).padStart(2, '0') + '-' + String(cst.getUTCDate()).padStart(2, '0');
}

// P1-3：商品搜索/分页。全量列表存 this._allProducts（不进 setData），渲染只放过滤后的前 100 条，
// 页面触底增量追加，避免数百 SKU 一次性 setData 造成首屏卡顿。
var PRODUCT_PAGE_SIZE = 100;
// 顾客自助单轻轮询间隔：驻留 POS 期间每 20s 刷一次待确认列表，
// 顾客扫码下单后摊主无需下拉刷新也能看到（onHide/onUnload 停止）。
var CUSTOMER_ORDER_POLL_MS = 20000;
function filterProducts(list, query) {
  var q = (query || '').trim().toLowerCase();
  if (!q) return list;
  return list.filter(function (item) {
    var name = item.sku_name || item.product_name || '';
    return String(name).toLowerCase().indexOf(q) >= 0;
  });
}

Page({
  behaviors: [skinBehavior],

  // 阻止弹窗/卡片内部 tap 冒泡到外层关闭区域。
  stopMaskTap: function () {},

  // N9-F1：收款播报开关（本地持久化，无后端依赖）
  togglePaymentVoice: function () {
    var on = PaymentFeedback.setEnabled(!this.data.paymentVoiceOn);
    this.setData({ paymentVoiceOn: on });
    wx.showToast({ title: on ? '收款播报已开启' : '收款播报已关闭', icon: 'none' });
  },
  data: {
    skin: 'noon', loading: true, submitting: false, offlineQrVisible: false, offlineQrMatrix: [], merchantName: '', demoBuild: false,
    products: [], cart: [], selectedCartIndex: -1, grossAmount: 0, discountAmount: 0, payableAmount: 0,
    // P1 优化：金额千分位展示字段（与上方数值字段一一对应，WXML 只绑 *Text）
    grossText: '0.00', discountText: '0.00', payableText: '0.00',
    // P1-3：商品搜索词 + 可售总数（products 只承载当前渲染的分页子集）
    productQuery: '', productTotal: 0,
    // V6 规格收银：长按/角标唤起的规格选择浮层（直点商品卡仍按标准价加购）
    showSpecSheet: false, specSheet: null,
    productViewMode: 'grid', // 'grid' (宫格触控) | 'scroll' (横滑列表)
    // N9 G3：扫码加购（scanning 防连点；scanNotice 承载解析/查询失败的可操作提示）
    scanning: false, scanNotice: null,
    // 支付
    paymentMethod: 'wechat',
    multiPay: false,  // 组合支付开关
    paySplit: {},     // {wechat: 0, cash: 0, alipay: 0, credit: 0}
    paymentMethods: [
      { key: 'wechat', label: '微信' }, { key: 'cash', label: '现金' },
      { key: 'alipay', label: '支付宝' }, { key: 'credit', label: '赊账' }
    ],
    // 订单列表
    records: [], pendingCount: 0, failedCount: 0, settlement: null,
    // 订单筛选：日期区间按 CST 业务日（后端 cst_day_bounds_utc 同口径），
    // 客户名走服务端模糊匹配；orderFilterActive 决定是否合并本地离线单及拉取条数。
    orderPeriod: 'all', orderStart: '', orderEnd: '', orderCustomerKw: '',
    orderFilterActive: false,
    // 挂单
    heldOrders: [], showHeld: false,
    // 顾客扫码自助单（待确认）：高峰免录入，摊主确认后进既有收款流程
    customerOrders: [], showCustomerOrders: false, customerOrderCount: 0,
    // N7 F-01：customer-confirm 已成功但 /pay 未完成（失败/取消）的自助单，
    // 本地持久化队列，跨页面重建不丢失；列表提供「继续收款 / 作废」入口。
    unpaidCustomerOrders: [],
    // 退款弹窗
    showRefund: false, refundOrder: null, refundReason: '', refundReturnStock: true, refundSubmitting: false,
    refundPartial: false, refundItems: [], refundItemsLoading: false,
    // 网络/加载错误态（P2：网络/空态/错误反馈）
    loadError: false, networkOnline: true,
    // 赊账客户历史（P2：赊账客户名输入，最多 5 条，加「其他」共 6 条，不超动作面板条目上限）
    recentCustomers: [],
    // 熟客集点（轻营销闭环）：收款选熟客 → 徽标 + 集满解锁「用点抵扣」立减
    loyaltySettings: null,        // {spend_per_point, points_per_yuan, threshold}（未开启时为 null）
    loyaltyCustomer: null,        // {name, points, ready, discount_available}
    usePoints: false,
    loyaltyDiscount: 0,
    loyaltyDiscountText: '0.00',
    cashReceived: 0,
    cashChangeText: '0.00',
    cashBreakdownText: '',
    cashChangeDue: true,
    frequentProducts: [],
    showBackToTop: false,
    undoState: { visible: false, title: '', countdown: 3 },
    showFailedOrders: false, failedOrders: [],
    bleConnected: false,
    bleWeight: '0.00',
    showScaleSimulator: false,
    showReceiptModal: false,
    receiptData: null,
    // N9-F1 收款确定性反馈：语音开关 + 到账卡
    paymentVoiceOn: true,
    paymentBanner: null,
    // 标杆高价值功能：生鲜损耗与毛利保本测算器 (美团开店宝 / 有赞生鲜标杆)
    showMarginCalc: false,
    marginPresets: marginCalc.PRESET_CATEGORIES,
    marginForm: {
      costPrice: '3.00',
      lossRate: 0.15,
      lossPercent: 15,
      targetMarginRate: 0.30,
      targetMarginPercent: 30,
      presetId: 'leafy'
    },
    marginMetrics: marginCalc.calculateMarginMetrics({ costPrice: 3.0, lossRate: 0.15, targetMarginRate: 0.30 }),
    // 标杆高价值功能：离线/立牌聚合收款码展示卡 (微信收款商业版标杆)
    showOfflineQr: false,
    showPaymentPopup: false,
    // P2-1 收银台单屏：订单查询收进 t-drawer（默认收起），周期 chip 收敛为 t-dropdown-menu
    showOrderDrawer: false,
    orderPeriodOptions: [
      { label: '全部', value: 'all' },
      { label: '今日', value: 'today' },
      { label: '近7天', value: '7d' },
      { label: '近30天', value: '30d' }
    ]
  },

  onLoad: function () {
    // 页面级网络恢复监听（P2）：网络从断→通时，若停留在 pos 页则自动重放离线订单。
    var self = this;
    this._isUnloaded = false;
    this.setData({ paymentVoiceOn: PaymentFeedback.isEnabled() });
    // N7 F-01：恢复「已接单待收款」队列（customer-confirm 成功、收款未完成的单）
    this.setData({ unpaidCustomerOrders: this._readUnpaidCustomerOrders() });
    this._netListener = function (res) {
      self.setData({ networkOnline: res.isConnected });
      if (res.isConnected) {
        self.syncPendingOrders();
        if (self.data.loadError) self.loadData();
      }
    };
    wx.onNetworkStatusChange(this._netListener);
    // 初始网络态
    wx.getNetworkType({
      success: function (res) {
        var online = res.networkType && res.networkType !== 'none';
        self.setData({ networkOnline: online });
      }
    });
  },

  onUnload: function () {
    this._isUnloaded = true;
    this._qrRenderSeq = (this._qrRenderSeq || 0) + 1;
    require('../../utils/page-cleanup').cleanup(this);
    if (this._netListener) wx.offNetworkStatusChange(this._netListener);
    this._netListener = null;
    // P1-3：清掉搜索防抖计时器，避免卸载后 setData。
    if (this._searchTimer) { clearTimeout(this._searchTimer); this._searchTimer = null; }
    if (this._orderKwTimer) { clearTimeout(this._orderKwTimer); this._orderKwTimer = null; }
    // 撤销气泡 3 秒倒计时同样要清（对照 finance.js onUnload），避免页面销毁后仍在后台 setData
    if (this._undoTimer) { clearInterval(this._undoTimer); this._undoTimer = null; }
    if (this._printTimer) { clearTimeout(this._printTimer); this._printTimer = null; }
    // BUG-005：页面卸载时断开蓝牙秤与热敏小票机并注销全局监听，避免回调叠加/泄漏
    try { require('../../utils/ble-scale').disconnect(); } catch (e) {}
    try { thermalPrinter.disconnectPrinter({ closeAdapter: false }); } catch (e) {}
    // N9-F1：到账卡计时器随页面卸载清理
    if (this._paymentBannerTimer) { clearTimeout(this._paymentBannerTimer); this._paymentBannerTimer = null; }
    // 顾客自助单轻轮询随页面卸载停止
    this._stopCustomerOrderPolling();
  },

  onShow: function () {
    this.applySkin(app.resolveSkin());
    // 修复（MOD-63）：权限敏感入口按角色显隐——日结 close/reopen（daily_settle）
    // 此前对无权限员工可见可点，点了才吃 403（退款入口走 openRefund 内部门）
    this.setData({
      canSettle: app.hasPermission && app.hasPermission('daily_settle'),
      demoBuild: !!(app.isDevBuild && app.isDevBuild()),
      // 小票/海报上的摊位名一律取真实登录商户，不再用「标杆摊位」等假名兜底
      merchantName: (app.globalData && app.globalData.merchantName) || '',
    });
    this.loadData();
    this.loadRecentCustomers();   // P2：预加载赊账客户历史
    this.loadLoyaltySettings();   // 熟客集点规则回显（未配置/未开启静默降级）
    // 修复（MOD-33）：后端 GET /pos/daily-settlement 挂 view_profit——
    // cashier/stocker/purchaser 每次进收银台都被 403 弹「当前身份无此权限」，
    // 按权限跳过请求（日结回显对该角色静默失效可接受）
    if (app.hasPermission && app.hasPermission('view_profit')) {
      this.loadSettlement();      // P1：回显今日日结状态，避免误覆盖
    }
    this.syncPendingOrders();
    this.loadHeldOrders();
    this.loadCustomerOrders();   // 顾客扫码自助单（待确认列表）
    this._startCustomerOrderPolling();
  },

  onHide: function () {
    // 驻留轮询只在页面可见时跑，切后台/离开立即停止
    this._stopCustomerOrderPolling();
  },

  // 错误态文案引导「下拉重试」，配置与处理器必须成对
  onPullDownRefresh: function () {
    this.syncPendingOrders();
    this.loadCustomerOrders();   // 下拉同样刷新待确认自助单
    this.loadData().then(function () { wx.stopPullDownRefresh(); });
  },

  /** 顾客自助单轻轮询：驻留期间定时拉待确认列表（静默失败，不打扰收银主流程） */
  _startCustomerOrderPolling: function () {
    var self = this;
    this._stopCustomerOrderPolling();
    this._customerOrderTimer = setInterval(function () {
      self.loadCustomerOrders();
    }, CUSTOMER_ORDER_POLL_MS);
  },

  _stopCustomerOrderPolling: function () {
    if (this._customerOrderTimer) {
      clearInterval(this._customerOrderTimer);
      this._customerOrderTimer = null;
    }
  },

  // 空态/错误态点按重试（空态区整体可点）：收银高峰下拉刷新不如直接点一下快；
  // 非错误态（加载中/正常空态）点按不动作
  retryLoad: function () {
    if (this.data.loadError && !this.data.loading) this.loadData();
  },

  // ==================== 数据加载 ====================

  loadData: function (opts) {
    var self = this;
    var currentMid = (app.getMerchantId && app.getMerchantId()) || null;
    if (this._productsMerchantId !== undefined && this._productsMerchantId !== currentMid) {
      this._allProducts = [];
      this._serverRecords = [];
      this._applyProductList();
    }
    this.setData({ loading: true, loadError: false });
    return Promise.all([
      app.request({ url: '/inventory/current' }),
      app.request({ url: this.fetchOrdersUrl() })
    ]).then(function (res) {
      if (self._isUnloaded) return;
      var products = (res[0] || []).filter(function (item) { return Number(item.current_qty) > 0; }).map(function (item) {
        var price = item.sale_price;
        // QA-05：商户自有建档 SKU 优先（名称/价格/ID），避免回退展示种子品类价
        if (price === null || price === undefined) price = item.own_sku_price;
        if (price === null || price === undefined) price = item.default_sale_price;
        if (price === null || price === undefined) price = money(Number(item.avg_cost || 0) * 1.3);
        var finalPrice = money(price);
        return Object.assign({}, item, {
          sku_name: item.own_sku_name || item.sku_name,
          sku_id: item.own_sku_id || item.sku_id || null,
          sale_price: finalPrice,
          // P1 优化：商品卡展示字段——千分位价格文本 + 价格异常标记（≥1万 或 ≥成本1000倍）
          // 只放数字文本，货币符号统一由 WXML 前缀渲染（历史上这里带了 ¥，导致「¥¥5.50」）
          priceText: fmt.money(finalPrice),
          priceWarn: fmt.isAbnormalPrice(finalPrice, item.avg_cost),
          price_is_promotion: item.promotion_price !== null && item.promotion_price !== undefined,
          price_is_estimated: (item.sale_price === null || item.sale_price === undefined) && (item.own_sku_price === null || item.own_sku_price === undefined) && !item.default_sale_price,
        });
      });
      // P1-3：全量商品存实例字段（不进 setData），渲染层只拿「过滤后前 100 条」。
      self._productsMerchantId = currentMid;
      self._allProducts = products;
      self._serverRecords = res[1] || [];
      self._applyProductList();
      self._updateFrequentProducts();
      // V6 规格收银：商品就绪后拉一次规格（失败静默，收银主流程不受影响）
      self._loadSpecs();
      self.setData({ records: self.mergePendingRecords(self._serverRecords), loading: false, loadError: false });
      // 商品数据就绪后再消费预订交接（失败时保留到下次进入，避免预订商品静默丢失）
      self._consumePosPreset();
    }).catch(function (err) {
      if (self._isUnloaded) return;
      // P2：区分网络错误与业务错误，避免把「无网络」误显示为「暂无库存」。
      // MP-020a：已有同商户商品缓存时刷新失败不清空 _allProducts / products 与订单缓存，保障离线继续收银。
      var isNet = err && err.type === 'network_error';
      var hasCache = Array.isArray(self._allProducts) && self._allProducts.length > 0;
      if (!hasCache) {
        self._allProducts = [];
        self._applyProductList();
      }
      self.setData({ loading: false, loadError: true, records: self.mergePendingRecords(self._serverRecords || []) });
      if (!(opts && opts.silent)) {
        wx.showToast({
          title: hasCache
            ? (isNet ? '网络异常，已保留缓存商品' : '刷新失败，已保留缓存商品')
            : (isNet ? '网络异常，请检查网络后重试' : '加载商品失败'),
          icon: 'none'
        });
      }
    });
  },

  /**
   * 消费「预订留货 → 收银台」一次性交接（app.globalData.posPreset）。
   * preorders.settlePreorder 核销后写入；POS 是 tab 页无法带参，只能走 globalData。
   * 仅在商品加载成功时调用；BUG-015：只在成功入车后置空，售罄/下架时保留到
   * 下次进入，避免预订商品静默丢失（与 loadData:202 注释口径一致）。
   */
  _consumePosPreset: function () {
    var preset = app.globalData.posPreset;
    if (!preset || !preset.sku_id) return;

    var product = null;
    (this._allProducts || []).forEach(function (p) {
      if (!product && p.sku_id === preset.sku_id) product = p;
    });
    if (!product) {
      app.globalData.posPreset = null;
      wx.showToast({ title: '预订商品已售罄或下架，请手动添加', icon: 'none', duration: 2500 });
      return;
    }

    var stock = Number(product.current_qty) || 0;
    var qty = Number(preset.quantity) || 1;
    if (stock <= 0 || qty <= 0) {
      app.globalData.posPreset = null;
      wx.showToast({ title: '预订商品暂无可售库存，请手动处理', icon: 'none', duration: 2500 });
      return;
    }
    if (stock > 0 && qty > stock) {
      qty = stock;
      wx.showToast({ title: '库存只剩 ' + stock + product.unit + '，已按库存带入', icon: 'none', duration: 2500 });
    }

    // 预定价优先（登记时与客约定），无预定价则按当日售价
    var presetPrice = Number(preset.price);
    var price = presetPrice > 0 ? presetPrice : product.sale_price;
    // 购物车里可能已有同品（先给别的客人加过），按「原有数量 + 预订数量」累加而非覆盖
    var priorQty = 0;
    (this.data.cart || []).forEach(function (c) {
      if (c.sku_id === preset.sku_id) priorQty = Number(c.quantity) || 0;
    });
    this.addToCart(product, price);

    var cart = this.data.cart.slice();
    var found = -1;
    for (var i = 0; i < cart.length; i++) {
      if (cart[i].sku_id === preset.sku_id) { found = i; break; }
    }
    if (found >= 0) {
      var target = Math.min(money(priorQty + qty), stock);
      if (cart[found].quantity !== target) {
        cart[found].quantity = target;
        this.updateCart(cart);
      }
    }
    if (preset.customer_name) this._presetCustomerName = preset.customer_name;
    // MOD-26：记住预订单 id——开单成功后才真正核销（fulfill），用户放弃开单
    // 时预订单保持待取，不再出现「已取货但一单未开」的凭空闭环
    if (preset.preorder_id) this._presetPreorderId = preset.preorder_id;
    // BUG-015：确认成功入车后才消费一次性交接数据
    app.globalData.posPreset = null;
    wx.showToast({ title: '已带入预订：' + (preset.item_name || product.sku_name), icon: 'none' });
  },

  /** 开单成功后回写预订单核销；失败不阻塞开单（409=别端已核销，静默）。 */
  _fulfillPreorderAfterSale: function () {
    var pid = this._presetPreorderId;
    if (!pid) return;
    this._presetPreorderId = null;
    this._fulfillPreorderById(pid);
  },

  /** 按预订单 id 核销（离线补传回调用：页面重建后实例字段已失，id 从队列单取）。 */
  _fulfillPreorderById: function (pid) {
    if (!pid) return;
    app.request({ url: '/ops/preorders/' + pid + '/fulfill', method: 'POST', data: {} })
      .catch(function (err) {
        if (err && err.statusCode === 409) return; // 已在别端核销
        wx.showToast({ title: '预订单核销失败，请在预订页手动确认', icon: 'none', duration: 3000 });
      });
  },

  // ==================== 订单筛选 ====================

  // 按当前筛选状态拼订单列表 URL。无筛选时 limit=10（保持「最近订单」轻量），
  // 带筛选时放宽到 100（后端 sanitize_limit 上限），足够覆盖一次查账窗口。
  fetchOrdersUrl: function () {
    var params = ['limit=' + (this.data.orderFilterActive ? 100 : 10)];
    if (this.data.orderStart) params.push('start=' + this.data.orderStart);
    if (this.data.orderEnd) params.push('end=' + this.data.orderEnd);
    var kw = (this.data.orderCustomerKw || '').trim();
    if (kw) params.push('customer_name=' + encodeURIComponent(kw));
    return '/pos/orders?' + params.join('&');
  },

  // 只刷新订单列表（筛选交互用），不动商品列表
  loadOrders: function () {
    var self = this;
    // BUG-035：withMeta 透传后端分页信封，拿到 total 渲染「共 N 笔 / 仅显示前 L 笔」，
    // 不再因 limit 封顶静默截断而无感知（对账盲区）。
    app.request({ url: this.fetchOrdersUrl(), withMeta: true }).then(function (resp) {
      if (self._isUnloaded) return;
      var list = resp.data || [];
      var meta = resp.meta || {};
      var total = typeof meta.total === 'number' ? meta.total : null;
      self._serverRecords = list;
      self.setData({
        records: self.mergePendingRecords(list),
        orderTotal: total,
        orderHasMore: total != null && list.length < total,
      });
    }).catch(function () {
      wx.showToast({ title: '订单加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  setOrderPeriod: function (e) {
    var p = e.currentTarget.dataset.period;
    var today = cstToday();
    var patch = { orderPeriod: p, orderStart: '', orderEnd: '' };
    if (p === 'today') { patch.orderStart = today; patch.orderEnd = today; }
    else if (p === '7d') { patch.orderStart = cstDateStr(-6); patch.orderEnd = today; }
    else if (p === '30d') { patch.orderStart = cstDateStr(-29); patch.orderEnd = today; }
    // chip 只管日期；客户名是独立条件，仍在则筛选保持激活
    patch.orderFilterActive = !!(patch.orderStart || (this.data.orderCustomerKw || '').trim());
    this.setData(patch, function () { this.loadOrders(); });
  },

  // v8.1：原生 picker 归零，改用统一交互层的日期弹层（快捷项「今天/昨天/本周/上月」仍可用）。
  pickOrderDateStart: function () {
    var self = this;
    ui.pickDate({ value: self.data.orderStart, mode: 'date', title: '选择开始日期' }).then(function (v) {
      if (v) self._applyCustomRange({ orderStart: v });
    });
  },
  pickOrderDateEnd: function () {
    var self = this;
    ui.pickDate({ value: self.data.orderEnd, mode: 'date', title: '选择结束日期' }).then(function (v) {
      if (v) self._applyCustomRange({ orderEnd: v });
    });
  },
  _applyCustomRange: function (patch) {
    var nextStart = patch.orderStart !== undefined ? patch.orderStart : this.data.orderStart;
    var nextEnd = patch.orderEnd !== undefined ? patch.orderEnd : this.data.orderEnd;
    if (nextStart && nextEnd && nextStart > nextEnd) {
      patch = Object.assign({}, patch, { orderStart: nextEnd, orderEnd: nextStart });
      wx.showToast({ title: '已自动调整日期顺序', icon: 'none' });
    }
    patch.orderPeriod = 'custom';
    patch.orderFilterActive = true;
    this.setData(patch, function () { this.loadOrders(); });
  },

  onOrderKwInput: function (e) {
    var self = this;
    var kw = (e.detail.value || '').trim();
    this.setData({
      orderCustomerKw: e.detail.value,
      orderFilterActive: !!(kw || this.data.orderStart || this.data.orderEnd),
    });
    if (this._orderKwTimer) clearTimeout(this._orderKwTimer);
    this._orderKwTimer = setTimeout(function () { self.loadOrders(); }, 300);
  },

  clearOrderFilter: function () {
    this.setData(
      { orderPeriod: 'all', orderStart: '', orderEnd: '', orderCustomerKw: '', orderFilterActive: false },
      function () { this.loadOrders(); }
    );
  },

  // P2-1 单屏：订单查询抽屉（默认收起）与周期下拉。复用既有 setOrderPeriod 状态机，
  // 不新增请求、不改筛选口径；下拉事件适配成等价的 dataset 事件交给既有方法。
  openOrderDrawer: function () {
    this.setData({ showOrderDrawer: true });
  },
  onOrderDrawerClose: function () {
    this.setData({ showOrderDrawer: false });
  },
  onOrderPeriodDropdownChange: function (e) {
    this.setOrderPeriod({ currentTarget: { dataset: { period: e.detail.value } } });
  },

  // ==================== 商品搜索 / 分页（P1-3） ====================

  // 以当前搜索词过滤 _allProducts，重置为前 100 条渲染。loadData / 搜索 / 清空统一走这里，
  // 保证刷新后仍保留搜索态。
  _applyProductList: function () {
    var base = filterProducts(this._allProducts || [], this.data.productQuery);
    this._displayBase = base;
    this._displayed = Math.min(base.length, PRODUCT_PAGE_SIZE);
    this.setData({
      products: base.slice(0, this._displayed),
      productTotal: (this._allProducts || []).length
    });
  },

  onProductSearchInput: function (e) {
    var self = this;
    var value = e.detail.value;
    // 200ms 防抖，避免每个按键都全量过滤 + setData。
    if (this._searchTimer) clearTimeout(this._searchTimer);
    this._searchTimer = setTimeout(function () {
      self._searchTimer = null;
      self.setData({ productQuery: value });
      self._applyProductList();
    }, 200);
  },

  onProductSearchClear: function () {
    if (this._searchTimer) { clearTimeout(this._searchTimer); this._searchTimer = null; }
    this.setData({ productQuery: '' });
    this._applyProductList();
  },

  // 页面触底增量追加下一批 100 条（基于当前过滤集）。
  onReachBottom: function () {
    if (!this._displayBase || this._displayed >= this._displayBase.length) return;
    var next = this._displayBase.slice(this._displayed, this._displayed + PRODUCT_PAGE_SIZE);
    this._displayed += next.length;
    this.setData({ products: this.data.products.concat(next) });
  },

  // ── V6 规格收银 ─────────────────────────────────────────────
  // 规格 CRUD 后端早已有（catalog /skus/{id}/specs），此前只有目录页能维护、
  // 销售链路带不出来。这里按 SKU 批量拉活跃规格（每批 100 个 id），商品卡
  // 出「N 规格」角标，长按/点角标弹浮层选分级价；拉取失败只影响角标，
  // 收银主流程与标准价下单完全不受影响。

  _loadSpecs: function () {
    var self = this;
    var seen = {};
    var ids = [];
    (this._allProducts || []).forEach(function (p) {
      if (p.sku_id && !seen[p.sku_id]) { seen[p.sku_id] = true; ids.push(p.sku_id); }
    });
    if (!ids.length) return;
    var merged = {};
    var chain = Promise.resolve();
    for (var i = 0; i < ids.length; i += 100) {
      (function (batch) {
        chain = chain
          .then(function () {
            return app.request({ url: '/catalog/specs?sku_ids=' + batch.join(',') });
          })
          .then(function (data) {
            var map = data || {};
            for (var k in map) merged[k] = map[k];
          })
          .catch(function () { /* 规格加载失败静默：角标不显示，下单走标准价 */ });
      })(ids.slice(i, i + 100));
    }
    chain.then(function () {
      self._specMap = merged;
      self._decorateSpecs();
    });
  },

  _decorateSpecs: function () {
    var map = this._specMap || {};
    (this._allProducts || []).forEach(function (p) {
      p.specCount = (map[p.sku_id] || []).length;
    });
    // 重新过滤渲染（保留当前搜索词），已显示的规格角标随之出现
    this._applyProductList();
  },

  openSpecSheet: function (e) {
    var product = this.data.products[Number(e.currentTarget.dataset.index)];
    if (!product || !product.sku_id) return;
    var specs = (this._specMap || {})[product.sku_id] || [];
    if (!specs.length) return;
    var base = Number(product.sale_price) || 0;
    var unit = product.unit || '斤';
    var options = specs.map(function (s) {
      var delta = Number(s.price_delta || 0);
      var price = Math.round((base + delta) * 100) / 100;
      return {
        spec_id: s.spec_id,
        name: s.name,
        price: price,
        priceText: fmt.money(price),
        deltaText: delta > 0 ? '+¥' + delta : (delta < 0 ? '-¥' + Math.abs(delta) : ''),
      };
    });
    haptic.light();
    this.setData({
      showSpecSheet: true,
      specSheet: {
        product: product,
        productName: product.sku_name || product.product_name,
        unit: unit,
        standardPriceText: fmt.money(base),
        options: options,
      },
    });
  },

  closeSpecSheet: function () {
    this.setData({ showSpecSheet: false });
  },

  selectSpec: function (e) {
    var sheet = this.data.specSheet;
    if (!sheet) return;
    var opt = sheet.options[Number(e.currentTarget.dataset.index)];
    if (!opt) return;
    this.setData({ showSpecSheet: false });
    this.addToCart(sheet.product, opt.price, { spec_id: opt.spec_id, name: opt.name });
  },

  selectStandardSpec: function () {
    var sheet = this.data.specSheet;
    if (!sheet) return;
    this.setData({ showSpecSheet: false });
    this.addToCart(sheet.product, sheet.product.sale_price, null);
  },

  loadHeldOrders: function () {
    var self = this;
    app.request({ url: '/pos/orders/held' }).then(function (data) {
      // QA2-15：held_at 为后端 UTC ISO 串，直出会显示原始串且与 CST 业务日差一天，统一转 CST 渲染
      var held = (data || []).map(function (o) {
        o.held_at_display = TimeFormat.cstTime(o.held_at);
        return o;
      });
      self.setData({ heldOrders: held });
    }).catch(function (err) {
      // P2：不再静默吞掉，明确提示用户挂单加载失败。
      var isNet = err && err.type === 'network_error';
      wx.showToast({ title: isNet ? '挂单加载失败：网络异常' : '挂单加载失败', icon: 'none' });
      self.setData({ heldOrders: [] });
    });
  },

  // ==================== 顾客扫码自助单 ====================
  // 顾客扫码选单提交『待确认订单』（不扣库存不动资金），摊主在此一键确认：
  // 确认 → 后端扣批次库存转 pending → 弹既有收款流程（/pos/orders/{id}/pay）；
  // 拒绝 → 整单作废释放预占。日结 close 窗口内后端会 409 拦截（与挂单同口径）。

  // ==================== N7 F-01：已接单·待收款自助单（可恢复队列）====================
  // 背景：customer-confirm 成功后订单已从 pending_confirm 转 pending 并扣了批次库存；
  // 若紧随的 /pay 失败或组合支付被取消，订单不再出现在「待确认」列表，摊主屏幕上
  // 该单凭空消失。后端 pay 端点接受 pending 状态（pos.py:898 只拦
  // pending_confirm/held/cancelled/refunded/partial_refund），故补收款复用同一 /pay
  // 端点；订单信息进本地队列，跨页面重建可恢复。
  _unpaidCustomerKey: 'posUnpaidCustomerOrders',

  _readUnpaidCustomerOrders: function () {
    try {
      var list = wx.getStorageSync(this._unpaidCustomerKey);
      if (!Array.isArray(list)) return [];
      var mid = (app.getMerchantId && app.getMerchantId()) || null;
      return list.filter(function (o) {
        return !o.merchant_id || !mid || o.merchant_id === mid;
      });
    } catch (e) { return []; }
  },

  _persistUnpaidCustomerOrders: function (list) {
    try {
      var mid = (app.getMerchantId && app.getMerchantId()) || null;
      var raw = wx.getStorageSync(this._unpaidCustomerKey);
      var others = Array.isArray(raw) && mid
        ? raw.filter(function (o) { return o.merchant_id && o.merchant_id !== mid; })
        : [];
      wx.setStorageSync(this._unpaidCustomerKey, others.concat(list));
    } catch (e) {}
    this.setData({ unpaidCustomerOrders: list });
  },

  _addUnpaidCustomerOrder: function (order) {
    var list = this._readUnpaidCustomerOrders();
    var exists = list.some(function (o) { return o.order_id === order.order_id; });
    if (exists) { this.setData({ unpaidCustomerOrders: list }); return; }
    list.push({
      merchant_id: (app.getMerchantId && app.getMerchantId()) || null,
      order_id: order.order_id,
      order_no: order.order_no,
      total_amount: order.total_amount,
      itemsText: order.itemsText || '',
      created_at_display: order.created_at_display || '',
      customer_note: order.customer_note || ''
    });
    this._persistUnpaidCustomerOrders(list);
  },

  _removeUnpaidCustomerOrder: function (orderId) {
    var list = this._readUnpaidCustomerOrders().filter(function (o) {
      return o.order_id !== orderId;
    });
    this._persistUnpaidCustomerOrders(list);
  },

  // 收款未完成（/pay 失败 / 组合支付取消）统一收口：队列保留该单 + 准确文案 + 刷新订单列表
  _onCustomerPayIncomplete: function (order) {
    this._addUnpaidCustomerOrder(order);
    this.setData({ submitting: false });
    this.loadData();
    wx.showToast({
      title: '已接单，收款未完成，可在「待收款自助单」继续处理',
      icon: 'none', duration: 3000
    });
  },

  /** 队列入口：对已接单未收款的自助单选方式补收款，复用 /pay 端点 */
  resumeCustomerPay: function (e) {
    var orderId = e.currentTarget.dataset.id;
    var order = (this.data.unpaidCustomerOrders || []).find(function (o) {
      return o.order_id === orderId;
    });
    if (!order) return;
    var self = this;
    ui.choose({
      title: '选择收款方式',
      items: [
        { label: '微信收款', value: 'wechat' },
        { label: '现金收款', value: 'cash' },
        { label: '组合支付', value: 'combined' }
      ]
    }).then(function (pick) {
      if (!pick) return;
      self._collectCustomerPay(order, pick.value);
    });
  },

  /** N7 F-01 总控协同收口：后端 B-01 已把 customer-reject 放宽到 pending，
   *  并对已扣库存的顾客自助单做 reverse-FIFO 批次回补 + sale 流水冲销
   *  （响应追加 rolled_back）。故「作废」直接复用现有端点即可闭环，
   *  无需新增 customer-void；成功后移除本地待收款队列并刷新库存。 */
  voidConfirmedCustomer: function (e) {
    var self = this;
    var orderId = e.currentTarget.dataset.id;
    var order = (this.data.unpaidCustomerOrders || []).find(function (o) {
      return o.order_id === orderId;
    });
    if (!order || this.data.submitting) return;
    ui.danger({
      title: '作废已接单自助单',
      content: '订单 ' + (order.order_no || '') + ' 尚未收款。作废后会撤销这笔单，并把已扣的库存退回，确认作废？',
      consequence: '月底对账会少这一笔，订单作废后无法恢复。',
      confirmText: '确认作废'
    }).then(function (ok) {
      if (!ok) return;
      self.setData({ submitting: true });
      app.request({
        url: '/pos/orders/' + orderId + '/customer-reject', method: 'POST', data: {}
      }).then(function (res) {
        self.setData({ submitting: false });
        self._removeUnpaidCustomerOrder(orderId);
        wx.showToast({
          title: (res && res.rolled_back) ? '已作废，库存已退回' : '已作废该单',
          icon: 'none'
        });
        self.loadCustomerOrders(); self.loadData();
      }).catch(function (err) {
        self.setData({ submitting: false });
        wx.showToast({
          title: (err && err.body && err.body.detail) || '作废失败，请重试或继续收款',
          icon: 'none'
        });
      });
    });
  },

  /** 对已 customer-confirm 的订单发起收款（单方式或组合），成功移除队列 */
  _collectCustomerPay: function (order, method) {
    var self = this;
    if (method === 'combined') {
      this._customerOrderWithCombined(order.order_id, order);
      return;
    }
    this.setData({ submitting: true });
    app.request({
      url: '/pos/orders/' + order.order_id + '/pay', method: 'POST',
      data: { amount: Number(order.total_amount), method: method }
    }).then(function () {
      self.setData({ submitting: false });
      self._removeUnpaidCustomerOrder(order.order_id);
      wx.showToast({ title: '已收款 ¥' + order.total_amount, icon: 'success' });
      PaymentFeedback.announce(order.total_amount);
      self.loadCustomerOrders(); self.loadData();
    }).catch(function (err) {
      self.setData({ submitting: false });
      self.loadData();
      wx.showToast({
        title: (err && err.body && err.body.detail) || '收款未完成，可在「待收款自助单」重试',
        icon: 'none', duration: 3000
      });
    });
  },

  loadCustomerOrders: function () {
    var self = this;
    app.request({ url: '/pos/orders/customer-pending', silentError: true }).then(function (data) {
      var list = (data || []).map(function (o) {
        o.created_at_display = TimeFormat.cstTime(o.created_at);
        o.itemsText = (o.items || []).map(function (it) {
          return it.product_name + '×' + it.quantity + it.unit;
        }).join('、');
        return o;
      });
      self.setData({ customerOrders: list, customerOrderCount: list.length });
    }).catch(function () {
      // 静默降级：待确认列表是辅助入口，不阻塞收银主流程
      self.setData({ customerOrders: [], customerOrderCount: 0 });
    });
  },

  toggleCustomerOrders: function () {
    haptic.light();
    var next = !this.data.showCustomerOrders;
    this.setData({ showCustomerOrders: next });
    if (next) this.loadCustomerOrders();
  },

  /** 一键接单：选收款方式 → customer-confirm（扣库存转 pending）→ 既有 /pay 收款。
   *  N7 F-01：两步拆开各自处理失败——customer-confirm 失败才提示「接单失败」；
   *  confirm 成功后先写入可恢复队列，再走 _collectCustomerPay（其失败/取消按真实状态提示）。 */
  confirmCustomerOrder: function (e) {
    var orderId = e.currentTarget.dataset.id;
    var self = this;
    var order = this.data.customerOrders.find(function (o) { return o.order_id === orderId; });
    if (!order) return;
    ui.choose({
      title: '接单并收款',
      items: [
        { label: '微信收款', value: 'wechat' },
        { label: '现金收款', value: 'cash' },
        { label: '组合支付', value: 'combined' },
        { label: '拒绝该单', value: 'reject', danger: true }
      ]
    }).then(function (pick) {
      if (!pick) return;
      if (pick.danger) {
        self._rejectCustomerOrder(order);
        return;
      }
      var method = pick.value;
      self.setData({ submitting: true });
      // 第一步：确认接单（扣批次库存 + 转 pending）
      app.request({
        url: '/pos/orders/' + orderId + '/customer-confirm', method: 'POST', data: {}
      }).then(function () {
        // 成功后立即入队：第二步 /pay 失败或组合支付取消时该单不再从屏幕消失
        self._addUnpaidCustomerOrder(order);
        self._collectCustomerPay(order, method);
      }).catch(function (err) {
        // 仅 customer-confirm 本身失败（库存不足/日结锁），订单仍为 pending_confirm
        self.setData({ submitting: false });
        self.loadCustomerOrders();
        wx.showToast({ title: (err && err.body && err.body.detail) || '接单失败', icon: 'none' });
      });
    });
  },

  _rejectCustomerOrder: function (order) {
    var self = this;
    ui.danger({
      title: '拒绝该自助单',
      content: '订单 ' + order.order_no + ' 将作废并通知顾客「摊主未接单」，确认拒绝？',
      consequence: '顾客会收到「摊主未接单」通知，该单作废后无法恢复，月底对账会少这一笔。',
      confirmText: '确认拒绝'
    }).then(function (ok) {
      if (!ok) return;
      app.request({
        url: '/pos/orders/' + order.order_id + '/customer-reject', method: 'POST', data: {}
      }).then(function () {
        wx.showToast({ title: '已拒绝该单', icon: 'none' });
        self.loadCustomerOrders(); self.loadData();
      }).catch(function (err) {
        wx.showToast({ title: (err.body && err.body.detail) || '拒绝失败', icon: 'none' });
      });
    });
  },

  /** 自助单组合支付：与挂单取单 _resumeWithCombined 同款分段选择，落到既有 /pay。
   *  N7 F-01：customer-confirm 已成功后取消不再静默结束——取消同样保留在待收款队列。 */
  _customerOrderWithCombined: function (orderId, order) {
    var self = this;
    var total = money(order.total_amount);
    var payments = [];
    var methods = [
      { key: 'wechat', label: '微信' }, { key: 'alipay', label: '支付宝' }, { key: 'cash', label: '现金' }
    ];
    function pickNext(remaining) {
      if (centEquals(remaining, 0)) { submit(); return; }
      ui.choose({
        title: '选择支付方式（剩 ¥' + remaining + '）',
        items: methods.map(function (m) {
          return { label: m.label + '（剩 ¥' + remaining + '）', value: m.key };
        })
      }).then(function (pick) {
        if (!pick) { self._onCustomerPayIncomplete(order); return; }
        promptAmount(pick.value, remaining);
      });
    }
    function promptAmount(method, remaining) {
      ui.prompt({
        title: methods.find(function (m) { return m.key === method; }).label + '金额',
        placeholder: '最多 ¥' + remaining,
        inputType: 'digit'
      }).then(function (val) {
        if (val === null) { self._onCustomerPayIncomplete(order); return; }
        var amt = money(val);
        if (!isFinite(Number(val)) || amt <= 0) { wx.showToast({ title: '金额必须大于0', icon: 'none' }); return; }
        if (amt > remaining + Number.EPSILON) { wx.showToast({ title: '金额超过剩余 ¥' + remaining, icon: 'none' }); return; }
        payments.push({ method: method, amount: amt });
        pickNext(money(remaining - amt));
      });
    }
    function submit() {
      self.setData({ submitting: true });
      app.request({
        url: '/pos/orders/' + orderId + '/pay', method: 'POST',
        data: { payments: payments, amount: total }
      }).then(function () {
        self.setData({ submitting: false });
        self._removeUnpaidCustomerOrder(orderId);
        wx.showToast({ title: '已收款 ¥' + total, icon: 'success' });
        PaymentFeedback.announce(total); // N9-F1 组合支付收款反馈
        self.loadCustomerOrders(); self.loadData();
      }).catch(function (err) {
        self.setData({ submitting: false });
        self.loadData();
        wx.showToast({
          title: (err && err.body && err.body.detail) || '收款未完成，可在「待收款自助单」重试',
          icon: 'none', duration: 3000
        });
      });
    }
    pickNext(total);
  },

  // P1：回显今日日结状态。后端 GET /pos/daily-settlement/{date} 在未日结时返回 status=open 的实时统计，
  // 已日结时返回 status=closed。setData 后 WXML 按钮会切换为「重新日结」，避免误覆盖。
  _decorateSettlement: function (data) {
    if (!data) return null;
    var out = Object.assign({}, data);
    out.isBalanced = Math.abs(out.diff_amount || 0) < 0.005;
    var moneyFields = ['total_sales', 'wechat_amount', 'cash_amount', 'credit_amount',
      'refund_amount', 'waste_cost', 'purchase_paid', 'customer_repay',
      'diff_amount', 'estimated_gross_profit', 'net_cash_flow'];
    moneyFields.forEach(function (k) {
      out[k + 'Text'] = fmt.money(out[k]);
    });
    return out;
  },

  loadSettlement: function () {
    var self = this;
    var today = cstToday();
    // silentError：403/失败不弹全局 toast（辅助回显，静默降级）
    app.request({ url: '/pos/daily-settlement/' + today, silentError: true }).then(function (data) {
      if (!data) return;
      // 已关闭则回填；status=open 时不预填 settlement，避免按钮文案歧义。
      if (data.status === 'closed') {
        self.setData({ settlement: self._decorateSettlement(data) });
      } else {
        self.setData({ settlement: null });
      }
    }).catch(function () {
      // 静默失败：日结回显是辅助提示，不应阻塞主流程。
    });
  },

  // P2：拉取最近 50 笔订单中的赊账客户名，去重后作为快速选择候选。
  loadRecentCustomers: function () {
    var self = this;
    app.request({ url: '/pos/orders?limit=50' }).then(function (data) {
      if (!data || !data.length) return;
      var seen = {};
      var names = [];
      data.forEach(function (o) {
        var n = (o.customer_name || '').trim();
        if (n && !seen[n]) { seen[n] = 1; names.push(n); }
      });
      self.setData({ recentCustomers: names.slice(0, 5) });
    }).catch(function () {});
  },

  // ==================== 熟客集点（轻营销闭环） ====================
  // 收款成功自动累点在后端完成；本页只做三件事：
  //   ① 拉集点规则（未开启则整块隐藏）；② 选熟客查点数徽标；
  //   ③ 集满解锁「用点抵扣」——抵扣额与后端 redeem_points_for_order 同口径。

  loadLoyaltySettings: function () {
    var self = this;
    app.request({ url: '/loyalty/settings', silentError: true }).then(function (s) {
      if (!s || !s.enabled) {
        self.setData({ loyaltySettings: null, loyaltyCustomer: null, usePoints: false, loyaltyDiscount: 0, loyaltyDiscountText: '0.00' });
        return;
      }
      self.setData({ loyaltySettings: { spend_per_point: s.spend_per_point, points_per_yuan: s.points_per_yuan, threshold: s.threshold } });
    }).catch(function () { /* 集点是增值功能，失败静默 */ });
  },

  // 收款区「熟客集点」行：历史熟客快捷选 + 手输兜底（与赊账客户选择同交互）
  openLoyaltyCustomer: function () {
    var recents = this.data.recentCustomers || [];
    var self = this;
    if (recents.length > 0) {
      ui.choose({
        title: '选择熟客',
        items: recents.map(function (name) { return { label: name, value: name }; })
          .concat([{ label: '其他（手输）', value: '__manual__' }])
      }).then(function (pick) {
        if (!pick) return;
        if (pick.index < recents.length) { self._loadLoyaltyCustomer(recents[pick.index]); return; }
        self._promptLoyaltyManualName();
      });
    } else {
      this._promptLoyaltyManualName();
    }
  },

  _promptLoyaltyManualName: function () {
    var self = this;
    ui.prompt({
      title: '熟客名称', placeholder: '例如：老陈'
    }).then(function (val) {
      if (val !== null && String(val || '').trim()) self._loadLoyaltyCustomer(String(val).trim());
    });
  },

  _loadLoyaltyCustomer: function (name) {
    var self = this;
    app.request({ url: '/loyalty/' + encodeURIComponent(name), silentError: true }).then(function (info) {
      if (!info) { wx.showToast({ title: '集点查询失败，请检查网络后重试', icon: 'none' }); return; }
      self.setData({
        loyaltyCustomer: {
          name: info.customer_name || name,
          points: Number(info.points) || 0,
          ready: !!info.ready,
          discount_available: Number(info.discount_available) || 0
        }
      });
      if (!info.ready && self.data.usePoints) self.setData({ usePoints: false });
      self._refreshTotals();
      if (info.ready) wx.showToast({ title: '已集满，可用点抵扣', icon: 'none' });
    }).catch(function () {
      wx.showToast({ title: '集点查询失败，请检查网络后重试', icon: 'none' });
    });
  },

  removeLoyaltyCustomer: function () {
    this.setData({ loyaltyCustomer: null, usePoints: false });
    this._refreshTotals();
    haptic.light();
  },

  // 用点抵扣开关：开 → 按当前应收收缩抵扣额；关 → 清零还原
  toggleUsePoints: function () {
    var data = this.data;
    if (!data.loyaltyCustomer || !data.loyaltyCustomer.ready) {
      wx.showToast({ title: '集满后才能用点抵扣', icon: 'none' });
      return;
    }
    this.setData({ usePoints: !data.usePoints });
    this._refreshTotals();
    haptic.light();
    if (this.data.usePoints && this.data.loyaltyDiscount < 1) {
      // 点数够但本单金额太小（不足 1 元立减）：与后端 redeem 校验同口径先拦
      this.setData({ usePoints: false });
      this._refreshTotals();
      wx.showToast({ title: '本单金额不足 1 元，暂不可抵扣', icon: 'none' });
    }
  },

  // 当前可用的集点立减额（元）。与后端同口径：
  //   立减 = min(floor(点数 / 每元点数), floor(优惠后应收 - 0.01))，至少 1 元才生效，
  //   保证应收不会被打到 0（后端单笔支付金额必须大于 0）。
  _recalcLoyaltyDiscount: function () {
    var data = this.data;
    if (!data.usePoints || !data.loyaltySettings || !data.loyaltyCustomer || !data.loyaltyCustomer.ready) return 0;
    var perYuan = Number(data.loyaltySettings.points_per_yuan) || 0;
    if (perYuan <= 0) return 0;
    var afterManual = money(data.grossAmount - Math.min(data.discountAmount, data.grossAmount));
    var headroom = Math.floor(money(afterManual - 0.01));
    var byPoints = Math.floor(Number(data.loyaltyCustomer.points) / perYuan);
    var d = Math.min(byPoints, Math.max(headroom, 0));
    return d >= 1 ? d : 0;
  },

  // 汇总重算统一出口：应收 = 商品金额 - 整单优惠 - 集点抵扣（≥0）。
  // updateCart / 抹零 / 改优惠 / 集点开关变化后都走这里，保证金额口径一处收敛。
  _refreshTotals: function () {
    var data = this.data;
    var loyalty = this._recalcLoyaltyDiscount();
    var discount = Math.min(data.discountAmount, data.grossAmount);
    var payable = Math.max(money(data.grossAmount - discount - loyalty), 0);
    this.setData({
      loyaltyDiscount: loyalty,
      loyaltyDiscountText: fmt.money(loyalty),
      payableAmount: payable,
      payableText: fmt.money(payable),
    });
    this._recalcCashChange(payable);
    this._updatePaySplit();
  },

  mergePendingRecords: function (serverRecords) {
    var mid = app.getMerchantId() || null;
    // 只展示当前商户的离线单（无归属旧单保留可见，便于发现和处理）：
    // 换商户后把上一家的待传单混进本店订单列表会造成对账误读。
    var pending = (wx.getStorageSync('pendingPosOrders') || []).filter(function (x) {
      return !x.merchant_id || x.merchant_id === mid;
    });
    var stats = posOffline.counts(mid);
    this.setData({ pendingCount: stats.pending, failedCount: stats.failed });
    // 带筛选时本地离线单按同一条件过滤：离线单都是当天的，日期上只在
    // 筛选区间覆盖今天时保留；客户名做同样的模糊匹配。
    var f = this.data;
    if (f.orderFilterActive) {
      var kw = (f.orderCustomerKw || '').trim().toLowerCase();
      var today = cstToday();
      var todayInRange = (!f.orderStart || today >= f.orderStart) && (!f.orderEnd || today <= f.orderEnd);
      pending = pending.filter(function (x) {
        if (!todayInRange) return false;
        if (kw && String(x.customer_name || '').toLowerCase().indexOf(kw) < 0) return false;
        return true;
      });
    }
    // QA2-15：created_at（后端 UTC 串 / 本地 toISOString）统一转 CST「MM-DD HH:mm」再渲染
    var local = pending.map(function (x) {
      return { order_id: x.client_id, order_no: '本地-' + x.client_id.slice(0, 8), total_amount: x.payable, status: x.status, created_at: x.created_at, created_at_display: TimeFormat.cstTime(x.created_at), payment_method: x.payment_method, customer_name: x.customer_name };
    });
    (serverRecords || []).forEach(function (o) { o.created_at_display = TimeFormat.cstTime(o.created_at); });
    return local.concat(serverRecords || []);
  },

  // ==================== 购物车与视图 ====================

  switchProductView: function (e) {
    var mode = e.currentTarget.dataset.mode;
    if (mode && mode !== this.data.productViewMode) {
      haptic.light();
      this.setData({ productViewMode: mode });
    }
  },

  scrollToCart: function () {
    haptic.light();
    wx.pageScrollTo({
      selector: '.cart',
      duration: 300,
      fail: function () {}
    });
  },

  addProduct: function (e) {
    var index = Number(e.currentTarget.dataset.index);
    var product = this.data.products[index];
    if (!product) return;
    var self = this;
    if (Number(product.sale_price) <= 0) {
      ui.prompt({
        title: '设置售价', placeholder: '请输入每' + product.unit + '售价', inputType: 'digit'
      }).then(function (val) {
        if (val === null) return;
        var price = Number(val);
        // X16：售价合法区间与后端口径对齐为 (0, 1000000]（0 与 100 万均不含/含边界——
        // 后端为 0~100 万含上界，原前端只校验 >0、无上限，边界提示不一致）。
        // 校验失败只弹这一个 toast，且不加购、不发 PUT（_persistSkuPrice 的后端错误
        // 兜底 toast 与 app 层 422 toast 由此不再触发，消除双 toast）；
        // NaN/Infinity 不满足区间条件，同样落到此提示分支。
        if (price > 0 && price <= 1000000) {
          // P2：弹框输入的售价同步写回 SKU 档案，避免下次加购重复输入。
          product.sale_price = money(price);
          product.priceText = fmt.money(product.sale_price);
          product.priceWarn = fmt.isAbnormalPrice(product.sale_price, product.avg_cost);
          product.price_is_estimated = false;
          self._applyProductList();
          self._persistSkuPrice(product, price);
          self.addToCart(product, price);
        } else wx.showToast({ title: '售价需大于0且不超过100万', icon: 'none' });
      });
      return;
    }
    this.addToCart(product, product.sale_price);
  },

  // P2：调用已有 PUT /catalog/skus/{id} 写回 default_sale_price。
  // 失败不阻塞加购（仅本次有效），由 toast 提示。
  // X16：加购入口已按 (0, 1000000] 前端校验，正常不会带超限价格走到这里；
  // 本方法的失败 toast 仅作绕过前端（极端/并发场景）时的兜底，保留不删。
  _persistSkuPrice: function (product, price) {
    if (!product || !product.sku_id) return;
    app.request({
      url: '/catalog/skus/' + product.sku_id, method: 'PUT', data: { default_sale_price: price }
    }).then(function () {
      wx.showToast({ title: '售价已更新档案', icon: 'none' });
    }).catch(function () {
      wx.showToast({ title: '售价仅本次有效，档案未更新', icon: 'none' });
    });
  },

  addToCart: function (product, price, spec) {
    var cart = this.data.cart.slice();
    // V6 规格收银：spec = {spec_id, name} 时同品不同规格各自成行
    // （合并键 product_id + specification_id），null = 标准价行。
    var specId = spec ? spec.spec_id : null;
    var specName = spec ? spec.name : '';
    function cartKey(item) { return String(item.product_id) + '::' + (item.specification_id || ''); }
    var targetKey = String(product.product_id) + '::' + (specId || '');
    var found = -1;
    for (var i = 0; i < cart.length; i++) if (cartKey(cart[i]) === targetKey) found = i;
    var stock = Number(product.current_qty);
    if (found >= 0) {
      // P1：放宽余量<1时的加购拦截，菜摊/肉摊 0.3/0.5 斤仍可销售。步长仍按 1 斤，
      // 超过 max_qty 由 editQty 输入精确称重值。
      var nextQty = money(cart[found].quantity + 1);
      if (nextQty > Number(cart[found].max_qty) + Number.EPSILON) { wx.showToast({ title: '已达库存上限 ' + cart[found].max_qty + cart[found].unit, icon: 'none' }); return; }
      cart[found].quantity = nextQty;
    } else {
      // P1：current_qty <= 0 才视为库存不足；余量不足 1 斤时，默认加购全部余量。
      if (stock <= 0) { wx.showToast({ title: '库存不足', icon: 'none' }); return; }
      var initQty = stock < 1 ? money(stock) : 1;
      // avg_cost 仅供购物车行「价格异常」判定用（不参与结算，order.items 不携带）
      cart.push({ _cart_key: product.product_id + '::' + (specId || 'std'), product_id: product.product_id, sku_id: product.sku_id, specification_id: specId, spec_name: specName, product_name: product.sku_name || product.product_name, quantity: initQty, max_qty: product.current_qty, unit: product.unit, unit_price: money(price), avg_cost: product.avg_cost });
    }
    this.updateCart(cart);
    haptic.light();
  },

  // ── N9 G3 · 生鲜称重计价码扫码加购 ──────────────────────────────
  // 链路：wx.scanCode → parseWeightBarcode（金额位一律忽略，只取商品码 + 重量）
  //      → GET /catalog/skus?barcode= 查 SKU → 按解析出的 qty 入购物车。
  // 安全口径：绝不把计价码里的金额位当金额提交；金额由 SKU 单价 × qty 重算，
  // 与本页 addToCart / updateCart 既有结算口径完全一致，不触碰资金恒等式。
  scanAddToCart: function () {
    var self = this;
    if (this.data.scanning) return;
    this.setData({ scanning: true, scanNotice: null });
    wx.scanCode({
      onlyFromCamera: false,
      scanType: ['barCode', 'qrCode'],
      success: function (res) {
        self.setData({ scanning: false });
        self._handleScannedCode(res && res.result);
      },
      fail: function () {
        // 用户主动取消扫码不打扰；解析/查询失败由后续步骤给可操作提示
        self.setData({ scanning: false });
      }
    });
  },

  dismissScanNotice: function () {
    this.setData({ scanNotice: null });
  },

  goCatalog: function () {
    wx.navigateTo({ url: '/pages/catalog/catalog' });
  },

  _handleScannedCode: function (raw) {
    var parsed = WeightBarcode.parseWeightBarcode(raw);
    if (!parsed.ok) {
      haptic.medium();
      this.setData({
        scanNotice: {
          title: '无法识别该计价码',
          desc: parsed.reason + '。可重新扫码，或用上方商品名称手动加购。',
          retry: true
        }
      });
      return;
    }
    this._lookupScannedSku(parsed);
  },

  _lookupScannedSku: function (parsed) {
    var self = this;
    var seq = (this._scanSeq || 0) + 1;
    this._scanSeq = seq;
    this.setData({
      scanNotice: {
        title: '已识别计价码，正在查商品…',
        desc: '商品码 ' + parsed.skuCode + ' · 重量/数量 ' + parsed.qty,
        retry: false
      }
    });
    function query(code) {
      // 只提交条码/商品码；解析出的 qty 仅用于本地加购，金额位从未进入请求。
      return app.request({ url: '/catalog/skus', data: { barcode: code, page: 1, page_size: 20 } });
    }
    // 先按 5 位商品码精确匹配；查不到再按完整 13 位码回退（兼容 SKU 登记整码）。
    query(parsed.skuCode).then(function (list) {
      if (self._scanSeq !== seq) return;
      if (Array.isArray(list) && list.length) return self._applyScannedSku(parsed, list);
      return query(parsed.barcode).then(function (list2) {
        if (self._scanSeq !== seq) return;
        return self._applyScannedSku(parsed, list2);
      });
    }).catch(function (err) {
      if (self._scanSeq !== seq) return;
      haptic.medium();
      var detail = err && err.body && (err.body.detail || err.body.message);
      self.setData({
        scanNotice: {
          title: '商品查询失败',
          desc: (detail ? String(detail) : '网络异常，请检查网络') + '。可重新扫码，或用商品名称手动加购。',
          retry: true
        }
      });
    });
  },

  _applyScannedSku: function (parsed, list) {
    var arr = Array.isArray(list) ? list : ((list && (list.items || list.skus)) || []);
    if (!arr.length) {
      this.setData({
        scanNotice: {
          title: '未找到该计价码对应的商品',
          desc: '商品码 ' + parsed.skuCode + ' 未在商品档案登记条码。请到「商品管理」补登条码，或先用商品名称手动加购。',
          retry: true
        }
      });
      return;
    }
    var sku = arr[0] || {};
    var skuId = sku.sku_id != null ? String(sku.sku_id) : '';
    // 库存 / 售价 / 单位取自本页 /inventory/current 已加载的真实库存行；
    // 不信任计价码内的任何金额位，金额由 SKU 单价 × qty 重算。
    var product = null;
    var all = this._allProducts || [];
    for (var i = 0; i < all.length; i++) {
      if (skuId && String(all[i].sku_id || '') === skuId) { product = all[i]; break; }
    }
    if (!product) {
      this.setData({
        scanNotice: {
          title: '该商品暂无可售库存',
          desc: (sku.name || '该商品') + ' 尚未入库或已售罄，请先采购入库，或用商品名称手动加购。',
          retry: true
        }
      });
      return;
    }
    var price = Number(product.sale_price);
    if (!(price > 0)) {
      this.setData({
        scanNotice: {
          title: '该商品尚未设置售价',
          desc: '请先在商品卡片设置售价后重试扫码，金额不会取自计价码。',
          retry: true
        }
      });
      return;
    }
    if (!this._addScannedToCart(product, price, parsed.qty)) return;
    this.setData({ scanNotice: null });
    wx.showToast({ title: '已加购 ' + parsed.qty + product.unit, icon: 'success' });
  },

  /** 按解析出的重量/数量入车（与 addToCart 同口径：不超库存、同行累加）。 */
  _addScannedToCart: function (product, price, qty) {
    var cart = this.data.cart.slice();
    var max = Number(product.current_qty);
    // 购物车数量按本页既有口径 money() 收敛到 2 位（与 editQty 一致）；
    // 计价码可解析到 3 位小数，过小的读数会被收敛为 0，这里显式拦截不让 0 数量入车。
    var addQty = money(qty);
    if (!(addQty > 0) || addQty > max + Number.EPSILON) {
      wx.showToast({ title: addQty > 0 ? '称重数量超过当前库存 ' + max + product.unit : '称重数量过小，请重新称重', icon: 'none' });
      return false;
    }
    var found = -1;
    for (var i = 0; i < cart.length; i++) {
      if (cart[i].product_id === product.product_id && !cart[i].specification_id) { found = i; break; }
    }
    if (found >= 0) {
      var next = money(cart[found].quantity + addQty);
      if (next > Number(cart[found].max_qty) + Number.EPSILON) {
        wx.showToast({ title: '加购后超过库存上限', icon: 'none' });
        return false;
      }
      cart[found].quantity = next;
    } else {
      cart.push({
        _cart_key: product.product_id + '::std',
        product_id: product.product_id, sku_id: product.sku_id,
        specification_id: null, spec_name: '',
        product_name: product.sku_name || product.product_name,
        quantity: addQty, max_qty: product.current_qty, unit: product.unit,
        unit_price: money(price), avg_cost: product.avg_cost
      });
    }
    this.updateCart(cart);
    haptic.light();
    return true;
  },

  changeQty: function (e) {
    var index = Number(e.currentTarget.dataset.index);
    var delta = Number(e.currentTarget.dataset.delta);
    var cart = this.data.cart.slice();
    if (!cart[index]) return;
    var nextQty = money(cart[index].quantity + delta);
    if (nextQty > Number(cart[index].max_qty) + Number.EPSILON) { wx.showToast({ title: '不能超过当前库存 ' + cart[index].max_qty + cart[index].unit, icon: 'none' }); return; }
    var oldCart = this.data.cart.slice();
    var removedItem = cart[index];
    this._keyBuffer = '';
    this._keyJustStarted = true;
    cart[index] = Object.assign({}, cart[index], { quantity: nextQty });
    if (cart[index].quantity <= 0) {
      cart.splice(index, 1);
      var sel = this.data.selectedCartIndex;
      if (sel === index) this.setData({ selectedCartIndex: -1 });
      else if (sel > index) this.setData({ selectedCartIndex: sel - 1 });
      var self = this;
      this._triggerUndo(removedItem.product_name, function () {
        self.updateCart(oldCart);
      });
    }
    this.updateCart(cart);
    haptic.light();
  },

  editQty: function (e) {
    var index = Number(e.currentTarget.dataset.index);
    var item = this.data.cart[index];
    var self = this;
    if (!item) return;
    ui.prompt({
      title: item.product_name + '称重', placeholder: '输入数量（' + item.unit + '）',
      value: String(item.quantity), inputType: 'digit'
    }).then(function (val) {
      if (val === null) return;
      var qty = Number(val);
      if (!isFinite(qty) || qty < 0) { wx.showToast({ title: '请输入有效数量', icon: 'none' }); return; }
      if (qty > Number(item.max_qty)) { wx.showToast({ title: '不能超过当前库存 ' + item.max_qty + item.unit, icon: 'none' }); return; }
      if (qty > 0) {
        self._keyBuffer = '';
        self._keyJustStarted = true;
        var cart = self.data.cart.slice();
        cart[index] = Object.assign({}, cart[index], { quantity: money(qty), _lockedLineTotal: null, _lockedQty: null, colloquialWeight: '' });
        self.updateCart(cart);
      }
    });
  },

  /**
   * Phase 3 · Round 8：定额反算斤两（「老板给我来 10 块钱的」）
   * 支持 dataset.amount 直传（快捷/测试）或弹出 ui.prompt 输入目标金额。
   */
  reverseWeighCartItem: function (e) {
    var self = this;
    var cart = this.data.cart || [];
    if (!cart.length) {
      wx.showToast({ title: '请先添加商品到本单', icon: 'none' });
      return Promise.resolve(null);
    }
    var ds = (e && e.currentTarget && e.currentTarget.dataset) || {};
    var index = ds.index != null
      ? Number(ds.index)
      : (this.data.selectedCartIndex >= 0 && this.data.selectedCartIndex < cart.length
        ? this.data.selectedCartIndex
        : cart.length - 1);
    var item = cart[index];
    if (!item) return Promise.resolve(null);
    var smartWeigh = require('../../utils/smart-weigh');

    var applyAmount = function (rawVal) {
      var res = smartWeigh.calcReverseWeight(rawVal, item.unit_price);
      if (!res.ok) {
        wx.showToast({ title: res.message || '请输入有效目标金额', icon: 'none' });
        return null;
      }
      if (item.max_qty != null && res.weightJin > Number(item.max_qty) + Number.EPSILON) {
        wx.showToast({ title: '不能超过当前库存 ' + item.max_qty + (item.unit || '斤'), icon: 'none' });
        return null;
      }
      self._keyBuffer = '';
      self._keyJustStarted = true;
      var nextCart = self.data.cart.slice();
      nextCart[index] = Object.assign({}, nextCart[index], {
        quantity: res.weightJin,
        colloquialWeight: res.colloquialText,
        _lockedLineTotal: res.subtotal,
        _lockedQty: res.weightJin
      });
      self.updateCart(nextCart);
      haptic.light();
      wx.showToast({
        title: '已折算 ' + res.weightJinText + (item.unit || '斤') + '（' + res.colloquialText + '）',
        icon: 'none'
      });
      return res;
    };

    if (ds.amount != null && ds.amount !== '') {
      return Promise.resolve(applyAmount(ds.amount));
    }

    return ui.prompt({
      title: item.product_name + ' · 按元反算斤两',
      placeholder: '输入顾客买多少钱（单价 ¥' + item.unit_price + '/' + (item.unit || '斤') + '）',
      value: String(item.line_total || ''),
      inputType: 'digit'
    }).then(function (val) {
      if (val === null) return null;
      return applyAmount(val);
    });
  },

  updateCart: function (cart) {
    var gross = 0;
    cart.forEach(function (item) {
      if (item._lockedLineTotal != null && item._lockedQty === item.quantity) {
        item.line_total = money(item._lockedLineTotal);
      } else {
        item.line_total = money(item.quantity * item.unit_price);
      }
      // P1 优化：购物车行展示字段——千分位单价/小计 + 价格异常标记；原数值字段保持不动
      item.unitPriceText = fmt.money(item.unit_price);
      item.lineTotalText = fmt.money(item.line_total);
      item.priceWarn = fmt.isAbnormalPrice(item.unit_price, item.avg_cost);
      gross += item.line_total;
    });
    var discount = Math.min(this.data.discountAmount, gross);
    var grossR = money(gross), discountR = money(discount);
    this.setData({
      cart: cart, grossAmount: grossR, discountAmount: discountR,
      grossText: fmt.money(grossR), discountText: fmt.money(discountR)
    });
    // 应收 = 商品金额 - 整单优惠 - 集点抵扣，统一在 _refreshTotals 收敛
    this._refreshTotals();
  },

  quickMaling: function (e) {
    var type = e.currentTarget.dataset.type;
    var gross = this.data.grossAmount;
    var currentPayable = this.data.payableAmount;
    if (currentPayable <= 0) return;
    var target = currentPayable;
    if (type === 'fen') {
      target = Math.floor(currentPayable * 10) / 10;
    } else if (type === 'jiao') {
      target = Math.floor(currentPayable);
    }
    if (target < 0) target = 0;
    // 抹零只调「整单优惠」：目标应收已含集点抵扣，扣除后才是人工优惠部分
    var newDiscount = money(gross - target - this.data.loyaltyDiscount);
    if (newDiscount < 0) newDiscount = 0;
    this.setData({
      discountAmount: newDiscount,
      discountText: fmt.money(newDiscount),
    });
    this._refreshTotals();
    haptic.light();
    wx.showToast({ title: '已抹零至 ¥' + fmt.money(this.data.payableAmount), icon: 'none' });
  },

  resetMaling: function () {
    // 重置只清「整单优惠」，集点抵扣保持（点数是熟客资产，不随抹零清空）
    this.setData({
      discountAmount: 0,
      discountText: '0.00',
    });
    this._refreshTotals();
    haptic.light();
  },

  // ── 收银数字键盘 pos-keyboard 交互事件 ──
  selectCartItem: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var cur = this.data.selectedCartIndex;
    this.setData({ selectedCartIndex: cur === idx ? -1 : idx });
    this._keyJustStarted = true;
    this._keyBuffer = '';
    haptic.light();
  },

  onKeyboardInput: function (e) {
    var char = e.detail.value;
    if (app && app.globalData && app.globalData.elderMode) {
      try {
        var broadcast = require('../../utils/broadcast');
        broadcast.speakAssistance(char === '.' ? '点' : char);
      } catch (err) {}
    }
    var cart = this.data.cart.slice();
    if (!cart.length) return;
    var idx = (this.data.selectedCartIndex >= 0 && this.data.selectedCartIndex < cart.length)
      ? this.data.selectedCartIndex
      : cart.length - 1;
    var item = cart[idx];
    if (!item) return;

    // R10 修复：小数键此前形同虚设——每按一键立即 parseFloat 并把数量存为
    // 舍入后的 Number，「1.」解析回 1 后尾部小数点无法存活到下一键：
    // 1→.→5 得 15（超限被钳到库存上限）、0→.→5 与 .→5 得 5（前导零剥离），
    // 称重场景错 10 倍以上。改为维护按键原始串缓冲 _keyBuffer：每键在串上
    // 追加，落数仍走 money()；缓冲空（外部改数如 editQty / 模拟秤后）自动
    // 从当前数量串重建，保证串与落数不漂移。
    var buffer;
    if (this._keyJustStarted) {
      // 首键直接落位（'.'→'0.'），不再走追加链，避免首键被双写
      buffer = char === '.' ? '0.' : char;
      this._keyJustStarted = false;
    } else {
      buffer = this._keyBuffer || String(item.quantity || '');
      if (char === '.') {
        if (buffer.indexOf('.') >= 0) return; // 已有小数点：忽略重复点号
        buffer = buffer + '.';
      } else if (buffer === '0') {
        buffer = char; // 前导零剥离（与原逻辑同口径）
      } else {
        buffer = buffer + char;
      }
    }
    this._keyBuffer = buffer;

    var num = parseFloat(buffer);
    if (!isNaN(num)) {
      if (num > Number(item.max_qty)) {
        wx.showToast({ title: '不能超过当前库存 ' + item.max_qty + item.unit, icon: 'none' });
        num = Number(item.max_qty);
        this._keyBuffer = String(num); // 钳顶后缓冲同步到上限，续键从上限继续
      }
      item.quantity = money(num);
      this.updateCart(cart);
    }
  },

  onKeyboardDelete: function () {
    var cart = this.data.cart.slice();
    if (!cart.length) return;
    var idx = (this.data.selectedCartIndex >= 0 && this.data.selectedCartIndex < cart.length)
      ? this.data.selectedCartIndex
      : cart.length - 1;
    var item = cart[idx];
    if (!item) return;

    // R10：回退原始串缓冲（尾部小数点保留在缓冲里，回退后可继续补位）；
    // 串空时从当前数量串重建（覆盖 editQty / 模拟秤等外部改数后的回退）。
    var buffer = this._keyJustStarted ? '' : (this._keyBuffer || String(item.quantity || ''));
    this._keyJustStarted = false;
    buffer = buffer.slice(0, -1);
    this._keyBuffer = buffer;
    var num = parseFloat(buffer);
    item.quantity = isNaN(num) ? 0 : money(num);
    if (!buffer) this._keyJustStarted = true;
    this.updateCart(cart);
  },

  onKeyboardClear: function () {
    var cart = this.data.cart.slice();
    if (!cart.length) return;
    var idx = (this.data.selectedCartIndex >= 0 && this.data.selectedCartIndex < cart.length)
      ? this.data.selectedCartIndex
      : cart.length - 1;
    var item = cart[idx];
    if (item) {
      item.quantity = 0;
      this._keyJustStarted = true;
      this._keyBuffer = '';
      this.updateCart(cart);
    }
  },

  // ── TDesign t-popup & t-dialog 显隐状态同步 ──
  onOfflineQrVisibleChange: function (e) {
    var visible = !!(e && e.detail && e.detail.visible);
    if (!visible) {
      this._qrRenderSeq = (this._qrRenderSeq || 0) + 1;
    }
    this.setData({ offlineQrVisible: visible });
  },
  onSpecSheetVisibleChange: function (e) {
    this.setData({ showSpecSheet: e.detail.visible });
  },
  openPaymentPopup: function () {
    this.setData({ showPaymentPopup: true });
  },
  closePaymentPopup: function () {
    this.setData({ showPaymentPopup: false });
  },
  onPaymentPopupVisibleChange: function (e) {
    this.setData({ showPaymentPopup: e.detail.visible });
  },
  selectPopupPayment: function (e) {
    var method = e.currentTarget.dataset.method;
    if (this.data.multiPay) {
      this.setData({ multiPay: false, paymentMethod: method, showPaymentPopup: false });
    } else {
      this.setData({ paymentMethod: method, showPaymentPopup: false });
    }
  },
  toggleMultiPayAndClose: function () {
    this.toggleMultiPay();
    this.setData({ showPaymentPopup: false });
  },
  onScanDialogConfirm: function () {
    var notice = this.data.scanNotice;
    this.setData({ scanNotice: null });
    if (notice && notice.retry) {
      this.scanAddToCart();
    }
  },
  onScanDialogCancel: function () {
    var notice = this.data.scanNotice;
    this.setData({ scanNotice: null });
    if (notice && notice.retry) {
      this.goCatalog();
    }
  },
  onScaleSimulatorVisibleChange: function (e) {
    this.setData({ showScaleSimulator: e.detail.visible });
  },
  onReceiptVisibleChange: function (e) {
    this.setData({ showReceiptModal: e.detail.visible });
  },
  onRefundVisibleChange: function (e) {
    this.setData({ showRefund: e.detail.visible });
  },
  onFailedOrdersVisibleChange: function (e) {
    this.setData({ showFailedOrders: e.detail.visible });
  },

  // ── 现金找零速算器与配钞算法 ──
  setCashReceived: function (e) {
    var raw = e.currentTarget.dataset.val;
    var val = raw === 'exact' ? Number(this.data.payableAmount) : (Number(raw) || 0);
    this.setData({ cashReceived: val });
    this._recalcCashChange(this.data.payableAmount, val);
    try { var haptic = require('../../utils/haptic'); haptic.light(); } catch (err) {}
  },

  setCashCustom: function () {
    var self = this;
    ui.prompt({
      title: '自定实收现金额',
      placeholder: '请输入顾客付的现金额',
      value: String(self.data.cashReceived || ''),
      inputType: 'digit'
    }).then(function (input) {
      if (input === null) return;
      var val = Number(input) || 0;
      if (val > 0) {
        self.setData({ cashReceived: val });
        self._recalcCashChange(self.data.payableAmount, val);
      }
    });
  },

  clearCashReceived: function () {
    this.setData({ cashReceived: 0, cashChangeText: '0.00', cashBreakdownText: '', cashChangeDue: true });
    try { var haptic = require('../../utils/haptic'); haptic.light(); } catch (err) {}
  },

  _recalcCashChange: function (payable, received) {
    var rec = received !== undefined ? received : this.data.cashReceived;
    if (!rec) {
      this.setData({ cashChangeText: '0.00', cashBreakdownText: '', cashChangeDue: true });
      return;
    }
    var payableAmt = Number(payable) || 0;
    var diff = Math.round((rec - payableAmt) * 100) / 100;
    var absDiff = Math.abs(diff);

    // 零钱配钞速算器算法（整数分运算，避免 IEEE-754 0.3/0.1=2.9999 少计 1 角）
    var breakdown = [];
    if (diff > 0) {
      var remCents = Math.round(diff * 100);
      var notes = [
        { lab: '50元', vCents: 5000, unit: '张' },
        { lab: '20元', vCents: 2000, unit: '张' },
        { lab: '10元', vCents: 1000, unit: '张' },
        { lab: '5元', vCents: 500, unit: '张' },
        { lab: '1元', vCents: 100, unit: '枚' },
        { lab: '5角', vCents: 50, unit: '枚' },
        { lab: '1角', vCents: 10, unit: '枚' },
      ];
      notes.forEach(function (n) {
        var count = Math.floor(remCents / n.vCents);
        if (count > 0) {
          breakdown.push(n.lab + '×' + count + n.unit);
          remCents -= count * n.vCents;
        }
      });
    }

    this.setData({
      cashChangeText: fmt.money(absDiff),
      cashChangeDue: diff >= 0,
      cashBreakdownText: breakdown.length > 0 ? ('建议找零配钞：' + breakdown.join(' + ')) : '',
    });
  },

  // ── 3秒 Undo 撤销后悔药 ──
  _triggerUndo: function (title, restoreFn) {
    var self = this;
    if (this._undoTimer) {
      clearInterval(this._undoTimer);
      this._undoTimer = null;
    }
    this._restoreCallback = restoreFn;
    this.setData({
      undoState: {
        visible: true,
        title: title,
        countdown: 3,
      }
    });
    var count = 3;
    this._undoTimer = setInterval(function () {
      count--;
      if (count <= 0) {
        clearInterval(self._undoTimer);
        self._undoTimer = null;
        self.setData({ 'undoState.visible': false });
        self._restoreCallback = null;
      } else {
        self.setData({ 'undoState.countdown': count });
      }
    }, 1000);
  },

  executeUndo: function () {
    if (this._undoTimer) {
      clearInterval(this._undoTimer);
      this._undoTimer = null;
    }
    if (typeof this._restoreCallback === 'function') {
      this._restoreCallback();
      this._restoreCallback = null;
      try { var haptic = require('../../utils/haptic'); haptic.medium(); } catch (e) {}
      wx.showToast({ title: '已成功撤销恢复', icon: 'success' });
    }
    this.setData({ 'undoState.visible': false });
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

  // ── 高频常售商品热词置顶 ──
  _updateFrequentProducts: function () {
    var all = this._allProducts || this.data.products || [];
    var freqMap = wx.getStorageSync('pos_freq_counts') || {};
    var scored = all.map(function (p) {
      var id = String(p.product_id || p.sku_id);
      return { product: p, count: freqMap[id] || 0 };
    });
    scored.sort(function (a, b) { return b.count - a.count; });
    var top5 = scored.filter(function (x) { return x.count > 0; }).slice(0, 6).map(function (x) { return x.product; });
    if (!top5.length && all.length > 0) {
      top5 = all.slice(0, 4);
    }
    this.setData({ frequentProducts: top5 });
  },

  _recordProductTap: function (product) {
    if (!product) return;
    var id = String(product.product_id || product.sku_id);
    var freqMap = wx.getStorageSync('pos_freq_counts') || {};
    freqMap[id] = (freqMap[id] || 0) + 1;
    wx.setStorageSync('pos_freq_counts', freqMap);
    this._updateFrequentProducts();
  },

  addFrequentProduct: function (e) {
    var id = e.currentTarget.dataset.id;
    var all = this._allProducts || this.data.products || [];
    var found = all.find(function (p) { return String(p.product_id || p.sku_id) === String(id); });
    if (!found) return;
    if (Number(found.sale_price) <= 0) {
      var idx = (this.data.products || []).indexOf(found);
      if (idx >= 0) {
        this.addProduct({ currentTarget: { dataset: { index: idx } } });
        this._recordProductTap(found);
        return;
      }
    }
    this.addToCart(found, found.sale_price || found.price);
    this._recordProductTap(found);
  },

  copyCreditReminder: function (e) {
    var item = e.currentTarget.dataset.order;
    if (!item) return;
    var stall = app.globalData.merchantName || '千摊小铺';
    var customer = item.customer_name || '客户';
    var orderNo = item.order_no || (item.order_id ? 'ORD-' + String(item.order_id).slice(0, 8).toUpperCase() : '—');
    var amount = Number(item.total_amount || 0).toFixed(2);
    var text = '【' + stall + ' 经营对账单】\n尊敬的 ' + customer + '：\n您于 ' + (item.created_at_display || '近期') + ' 在本铺有 1 笔赊账消费，单号 ' + orderNo + '，金额 ¥' + amount + '。\n如有疑问请随时核对，祝您生活愉快！';
    wx.setClipboardData({
      data: text,
      success: function () {
        haptic.medium();
        wx.showToast({ title: '对账单已复制，可发微信', icon: 'success' });
      }
    });
  },

  toggleBleScale: function () {
    var self = this;
    var BleScale = require('../../utils/ble-scale');
    if (this.data.bleConnected) {
      BleScale.disconnect();
      this.setData({ bleConnected: false, bleWeight: '0.00' });
      wx.showToast({ title: '蓝牙秤已断开', icon: 'none' });
    } else {
      wx.showLoading({ title: '搜索蓝牙计价秤…' });
      BleScale.connect({
        onWeight: function (weight) {
          self.setData({ bleWeight: weight });
          var cart = self.data.cart;
          if (cart.length === 1 && Number(weight) > 0) {
            var qty = Number(weight);
            // 与 addToCart/changeQty 同口径：称重值不得超过当前库存，防止绕过库存上限超卖
            var maxQty = Number(cart[0].max_qty);
            if (qty > maxQty + Number.EPSILON) {
              qty = money(maxQty);
              // 秤持续推送读数，仅在首次触顶时提示一次，避免 toast 刷屏
              if (Number(cart[0].quantity) < maxQty - Number.EPSILON) {
                wx.hideLoading();
                wx.showToast({ title: '已按库存上限 ' + cart[0].max_qty + cart[0].unit + ' 计', icon: 'none' });
              }
            }
            cart[0].quantity = qty;
            self.updateCart(cart);
          }
        },
        onConnected: function () {
          wx.hideLoading();
          self.setData({ bleConnected: true });
          haptic.medium();
          wx.showToast({ title: '蓝牙秤连接成功', icon: 'success' });
        },
        onError: function (err) {
          wx.hideLoading();
          wx.showToast({ title: err || '请开启蓝牙或确认秤已开机', icon: 'none' });
        }
      });
    }
  },

  openScaleSimulator: function () {
    if (!(app.isDevBuild && app.isDevBuild())) {
      // 入口已按环境隐藏；这里再兜一层，防止旧实例或深链触达
      wx.showToast({ title: '模拟秤仅在开发版可用', icon: 'none' });
      return;
    }
    this.setData({ showScaleSimulator: true });
  },
  closeScaleSimulator: function () {
    this.setData({ showScaleSimulator: false });
  },
  simulateScaleWeight: function (e) {
    var weight = String(e.currentTarget.dataset.weight || '0.00');
    var haptic = require('../../utils/haptic');
    haptic.medium();
    this.setData({
      bleConnected: true,
      bleWeight: weight,
      showScaleSimulator: false
    });
    var cart = this.data.cart;
    if (cart.length > 0 && Number(weight) > 0) {
      var targetIdx = cart.length - 1;
      var qty = Number(weight);
      // 与 addToCart/editQty 同口径：模拟秤读数同样不得超过当前库存
      var maxQty = Number(cart[targetIdx].max_qty);
      var clamped = qty > maxQty + Number.EPSILON;
      if (clamped) qty = money(maxQty);
      cart[targetIdx].quantity = qty;
      this.updateCart(cart);
      wx.showToast({
        title: clamped
          ? '超过库存，已按上限 ' + cart[targetIdx].max_qty + cart[targetIdx].unit + ' 计'
          : '已自动称重「' + cart[targetIdx].product_name + '」' + weight + '斤',
        icon: 'none'
      });
    } else {
      wx.showToast({ title: '秤盘重量: ' + weight + ' 斤', icon: 'none' });
    }
  },

  editDiscount: function () {
    var self = this;
    ui.prompt({
      title: '整单优惠', value: String(this.data.discountAmount), placeholder: '输入优惠金额', inputType: 'digit'
    }).then(function (val) {
      if (val === null) return;
      var value = money(val);
      if (value >= 0 && value <= self.data.grossAmount) {
        self.setData({ discountAmount: value, discountText: fmt.money(value) });
        self._refreshTotals();
      }
      else wx.showToast({ title: '优惠金额不合法', icon: 'none' });
    });
  },

  // ==================== 支付 ====================

  toggleMultiPay: function () {
    var multi = !this.data.multiPay;
    this.setData({ multiPay: multi });
    if (multi) this._updatePaySplit();
  },

  _updatePaySplit: function () {
    if (!this.data.multiPay) return;
    var payable = this.data.payableAmount;
    var split = this.data.paySplit;
    var methods = ['wechat', 'cash', 'alipay', 'credit'];
    // Default: put everything on first non-credit method
    var assigned = 0;
    methods.forEach(function (m) { assigned += Number(split[m] || 0); });
    // P2：金额精度修复——使用整数分比较，去掉 0.01 容差，避免差异累积。
    if (!centEquals(assigned, payable)) {
      split = {};
      split['wechat'] = payable;
      this.setData({ paySplit: split });
    }
  },

  editPayAmount: function (e) {
    var method = e.currentTarget.dataset.method;
    var self = this;
    var current = this.data.paySplit[method] || 0;
    ui.prompt({
      title: paymentLabel(method) + '金额', value: String(current), placeholder: '输入金额', inputType: 'digit'
    }).then(function (input) {
      if (input === null) return;
      var val = money(input);
      // M6：isFinite 拦截 NaN/Infinity（money(1e999)=Infinity 原可通过 val>=0 校验），金额上界 1000 万
      if (isFinite(val) && val >= 0 && val <= 1e7) { var split = Object.assign({}, self.data.paySplit); split[method] = val; self.setData({ paySplit: split }); }
      else { wx.showToast({ title: '请输入有效金额（不超过1000万）', icon: 'none' }); }
    });
  },

  fillRemaining: function (e) {
    var method = e.currentTarget.dataset.method;
    var payable = this.data.payableAmount;
    var split = Object.assign({}, this.data.paySplit);
    var methods = ['wechat', 'cash', 'alipay', 'credit'];
    var assigned = 0;
    methods.forEach(function (m) { if (m !== method) assigned += Number(split[m] || 0); });
    split[method] = Math.max(0, payable - assigned);
    this.setData({ paySplit: split });
  },

  selectPayment: function (e) { this.setData({ paymentMethod: e.currentTarget.dataset.method }); },

  // ==================== 结账 ====================


  // ── 点单码立牌（顾客扫码自助下单，不含支付能力） ──
  openOfflineQrModal: function () {
    var haptic = require('../../utils/haptic');
    haptic.light();
    var mid = (app.globalData && app.globalData.merchantName)
      || wx.getStorageSync('merchantName')
      || wx.getStorageSync('qt_merchant_name')
      || '我的摊位';
    var self = this;
    this._qrRenderSeq = (this._qrRenderSeq || 0) + 1;
    var seq = this._qrRenderSeq;
    this.setData({
      offlineQrVisible: true,
      merchantName: mid,
      stallPosterLoading: true,
      stallPosterPath: '',
      stallPosterError: '',
    });

    // fail-closed：海报二维码必须编码后端签发的真实点单码 + 备案 H5 前缀拼出的
    // URL（原实现编 'QT-'+商户ID 假码 + 占位域名，扫出来即「点单码已失效」，
    // 却配着「可打印」按钮——与 stall-settings 点单码同款问题，印出去即无效页）。
    // 未配置 CUSTOMER_QR_BASE_URL（qr_url=null）或拉码失败时拒绝生成海报。
    app.request({ url: '/pos/customer-stall-code', silentError: true }).then(function (data) {
      if (self._isUnloaded || self._qrRenderSeq !== seq || !self.data.offlineQrVisible) return;
      if (!data || !data.qr_url) {
        self.setData({
          stallPosterLoading: false,
          stallPosterError: '点单二维码未生成：需在后端配置 CUSTOMER_QR_BASE_URL（备案 H5 规则前缀）后重开本窗口',
        });
        return;
      }
      self._renderStallPoster(mid, data.code, data.qr_url, seq);
    }).catch(function () {
      if (self._isUnloaded || self._qrRenderSeq !== seq || !self.data.offlineQrVisible) return;
      self.setData({
        stallPosterLoading: false,
        stallPosterError: '点单码获取失败，请检查网络后关闭窗口重试',
      });
    });
  },

  /** 用后端下发的真实码渲染立牌海报（画布节点常驻页面，弹窗打开后查询节点） */
  _renderStallPoster: function (stallName, stallCode, qrUrl, seq) {
    var self = this;
    try {
      var query = (typeof this.createSelectorQuery === 'function')
        ? this.createSelectorQuery()
        : wx.createSelectorQuery();
      query.select('#stallQrCanvas')
        .fields({ node: true, size: true })
        .exec(function (res) {
          if (self._isUnloaded || (seq !== undefined && self._qrRenderSeq !== seq) || !self.data.offlineQrVisible) return;
          if (res && res[0] && res[0].node) {
            var qrPoster = require('../../utils/qr-poster');
            qrPoster.renderStallPoster(res[0].node, {
              stallName: stallName,
              stallCode: stallCode,
              qrUrl: qrUrl,
              slogan: '手机扫码自助点单 · 极速结账免排队'
            }).then(function (path) {
              if (self._isUnloaded || (seq !== undefined && self._qrRenderSeq !== seq) || !self.data.offlineQrVisible) return;
              self.setData({
                stallPosterPath: path,
                stallPosterLoading: false
              });
            }).catch(function () {
              if (self._isUnloaded || (seq !== undefined && self._qrRenderSeq !== seq) || !self.data.offlineQrVisible) return;
              self.setData({ stallPosterLoading: false, stallPosterError: '海报生成失败，请关闭窗口重试' });
            });
          } else {
            self.setData({ stallPosterLoading: false, stallPosterError: '海报画布不可用，请重开本窗口' });
          }
        });
    } catch (e) {
      if (self._isUnloaded || (seq !== undefined && self._qrRenderSeq !== seq)) return;
      self.setData({ stallPosterLoading: false, stallPosterError: '海报生成失败，请关闭窗口重试' });
    }
  },

  saveStallPosterToAlbum: function () {
    var path = this.data.stallPosterPath;
    if (!path) {
      wx.showToast({ title: this.data.stallPosterError || '立牌生成中，请稍候', icon: 'none' });
      return;
    }
    if (typeof wx.saveImageToPhotosAlbum === 'function') {
      wx.saveImageToPhotosAlbum({
        filePath: path,
        success: function () {
          haptic.success();
          wx.showToast({ title: '立牌海报已保存到相册', icon: 'success' });
        },
        fail: function () {
          wx.showToast({ title: '已开启大图预览，可长按保存', icon: 'none' });
          if (typeof wx.previewImage === 'function') {
            wx.previewImage({ urls: [path] });
          }
        }
      });
    } else if (typeof wx.previewImage === 'function') {
      wx.showToast({ title: '已开启大图预览，可长按保存', icon: 'none' });
      wx.previewImage({ urls: [path] });
    }
  },

  previewFullPoster: function () {
    var path = this.data.stallPosterPath;
    if (path && typeof wx.previewImage === 'function') {
      wx.previewImage({ urls: [path] });
    }
  },

  closeOfflineQrModal: function () {
    var haptic = require('../../utils/haptic');
    haptic.light();
    this._qrRenderSeq = (this._qrRenderSeq || 0) + 1;
    this.setData({ offlineQrVisible: false });
  },

  noop: function () {},

  confirmOfflinePaid: function () {
    if (!this.data.cart.length) {
      this.setData({ offlineQrVisible: false });
      return;
    }
    // 「顾客已付款」只适用于单一现金/微信/支付宝：组合支付要分拆金额、
    // 赊账根本没有付款动作，两者都不该走离线记账。
    if (this.data.multiPay || this.data.paymentMethod === 'credit') {
      wx.showToast({ title: '请先选择现金、微信或支付宝单一收款方式', icon: 'none' });
      return;
    }
    var self = this;
    var haptic = require('../../utils/haptic');
    var posOffline = require('../../utils/pos-offline');
    var PaymentFeedback = require('../../utils/payment-feedback');
    var payable = this.data.payableAmount;
    var order = {
      client_id: offlineSync.uuidv4(),
      merchant_id: (app.getMerchantId && app.getMerchantId()) || null,
      customer_name: this._presetCustomerName || (this.data.loyaltyCustomer && this.data.loyaltyCustomer.name) || '',
      items: this.data.cart.map(function (it) {
        return {
          product_id: it.product_id,
          sku_id: it.sku_id || null,
          specification_id: it.specification_id || null,
          quantity: it.quantity || 1,
          unit: it.unit || '斤',
          unit_price: it.unit_price
        };
      }),
      gross_amount: this.data.grossAmount,
      discount_amount: this.data.discountAmount,
      total_amount: this.data.payableAmount,
      payable: this.data.payableAmount,
      // 按摊主实际选择的收款方式入账：此前固定写 wechat，现金收款会被记成
      // 微信收款，与渠道账单对账时出现假差异。
      payment_method: this.data.paymentMethod,
      preorder_id: this._presetPreorderId || null,
      deduct_points: !!(this.data.loyaltyCustomer && this.data.usePoints && this.data.loyaltyDiscount >= 1),
      source: 'offline_qr',
      status: 'pending',
      retries: 0,
      created_at: new Date().toISOString()
    };

    try {
      var enq = posOffline.enqueue(order);
      haptic.success();
      PaymentFeedback.announce(payable);
      this._keyBuffer = '';
      this._keyJustStarted = true;
      this._presetCustomerName = '';
      this.setData({
        offlineQrVisible: false, offlineQrMatrix: [],
        cart: [], selectedCartIndex: -1,
        grossAmount: 0,
        discountAmount: 0,
        payableAmount: 0,
        grossText: '0.00',
        discountText: '0.00',
        payableText: '0.00',
        multiPay: false, paySplit: {},
        loyaltyCustomer: null, usePoints: false,
        loyaltyDiscount: 0, loyaltyDiscountText: '0.00',
        cashReceived: 0, cashChangeText: '0.00', cashBreakdownText: '', cashChangeDue: true,
        pendingCount: (this.data.pendingCount || 0) + 1
      });
      wx.showToast({
        title: enq && enq.dropped > 0
          ? '离线保存（队列已满移除了旧单）'
          : '离线已收款 ¥' + payable + '，联网自动同步',
        icon: 'none'
      });
    } catch (e) {
      console.warn('offline qr err:', e);
      this.setData({ offlineQrVisible: false });
    }
  },

  checkout: function () {
    if (!this.data.cart.length || this.data.submitting) return;
    if (!checkoutGuard.acquire('pos_checkout', 5000)) {
      wx.showToast({ title: '开单处理中，请勿重复点击', icon: 'none' });
      return;
    }
    var self = this;
    var isCredit = this.data.multiPay
      ? (Number(this.data.paySplit.credit || 0) > 0)
      : this.data.paymentMethod === 'credit';
    if (isCredit) {
      // 熟客集点：赊账单没有真实收款，抵扣态在此清掉（后端 schema 层同样拒绝）
      if (this.data.usePoints) {
        this.setData({ usePoints: false });
        this._refreshTotals();
        wx.showToast({ title: '赊账订单不支持用点抵扣，已取消', icon: 'none' });
      }
      // P2：先展示历史客户快捷选择，降低同名异写造成的对账噪音。
      // R28：选中客户后先查信用档案（额度/停赊），超限只提醒、老板可现场放行。
      this._promptCustomerName(function (name) { self._checkCreditThenCheckout(name); });
    } else {
      this.doCheckout('');
    }
  },

  _checkCreditThenCheckout: function (customerName) {
    var self = this;
    if (!customerName) { this.doCheckout(''); return; }
    // 组合支付时只有「赊账」部分计入额度；整单赊账则用应收金额
    var amount = this.data.multiPay
      ? (Number(this.data.paySplit.credit) || 0)
      : this.data.payableAmount;
    if (!(amount > 0)) { this.doCheckout(customerName); return; }
    this.setData({ submitting: true });
    app.request({
      url: '/ops/customers/check-credit', method: 'POST',
      data: { customer_name: customerName, amount: amount },
      silentError: true,
    }).then(function (res) {
      self.setData({ submitting: false });
      if (!res || res.allowed) { self.doCheckout(customerName); return; }
      var lines = [(res.reason || '该客户暂不符合赊账条件') + '。'];
      if (res.credit_limit != null) {
        lines.push('当前欠款 ¥' + fmt.money(res.current_balance || 0) + ' · 额度 ¥' + fmt.money(res.credit_limit));
      }
      lines.push('仍要赊这笔吗？');
      ui.confirm({
        title: '赊账提醒',
        content: lines.join('\n'),
        confirmText: '仍要赊账',
        cancelText: '取消'
      }).then(function (ok) {
        if (ok) {
          self.doCheckout(customerName);
        } else {
          checkoutGuard.release('pos_checkout');
        }
      });
    }).catch(function () {
      self.setData({ submitting: false });
      // 信用校验失败（离线/接口异常）不阻塞开单，收银优先
      self.doCheckout(customerName);
    });
  },

  // P2：客户名输入——优先用 ActionSheet 展示历史客户，选「其他」再走手输。
  _promptCustomerName: function (cb) {
    var recents = this.data.recentCustomers || [];
    var self = this;
    // 预订带入的客户名只服务当前这一单，取用即清，避免下一单误填
    var presetName = this._presetCustomerName || '';
    this._presetCustomerName = '';
    if (recents.length > 0) {
      ui.choose({
        title: '选择赊账客户',
        items: recents.map(function (name) { return { label: name, value: name }; })
          .concat([{ label: '其他（手输）', value: '__manual__' }])
      }).then(function (pick) {
        if (pick && pick.index < recents.length) { cb(recents[pick.index]); return; }
        // 选「其他」或取消动作面板时回退到手输，避免阻塞赊账开单。
        self._promptManualCustomerName(cb, presetName);
      });
    } else {
      self._promptManualCustomerName(cb, presetName);
    }
  },

  _promptManualCustomerName: function (cb, presetName) {
    ui.prompt({
      title: '赊账客户', placeholder: '例如：张记饭店', value: presetName || ''
    }).then(function (val) {
      if (val !== null && String(val || '').trim()) {
        cb(String(val).trim());
      } else {
        checkoutGuard.release('pos_checkout');
      }
    });
  },

  doCheckout: function (customerName) {
    if (this.data.submitting && !checkoutGuard.isLocked('pos_checkout')) return;
    checkoutGuard.acquire('pos_checkout', 5000);
    this.setData({ submitting: true });
    var self = this;
    var payable = this.data.payableAmount;

    if (this.data.multiPay) {
      // Validate combined payment total
      var split = this.data.paySplit;
      var totalSplit = money((Number(split.wechat) || 0) + (Number(split.cash) || 0) + (Number(split.alipay) || 0) + (Number(split.credit) || 0));
      // P2：金额精度——严格按整数分匹配，避免容差累积。
      if (!centEquals(totalSplit, payable)) {
        checkoutGuard.release('pos_checkout');
        this.setData({ submitting: false });
        wx.showToast({ title: '组合支付合计 ¥' + totalSplit + ' ≠ 应收 ¥' + payable, icon: 'none', duration: 2500 });
        return;
      }
    }

    // 熟客集点：选了熟客则随单带客户名（收款成功后端自动累点）；
    // 开「用点抵扣」且立减额 ≥1 元时置 deduct_points（赊账单入口已清抵扣态，
    // 抵扣额与后端 redeem_points_for_order 同口径，随 client_id 幂等可安全补传）。
    var deductPoints = false;
    if (this.data.loyaltyCustomer) {
      customerName = customerName || this.data.loyaltyCustomer.name;
      if (this.data.usePoints && this.data.loyaltyDiscount >= 1) deductPoints = true;
    }

    var order = {
      client_id: offlineSync.uuidv4(), created_at: new Date().toISOString(), status: 'pending', retries: 0,
      // H-M02（QA 2026-10-10）：离线单必须归属商户 —— 换商户登录后
      // syncPendingOrders 只发当前商户的离线单，杜绝「A 摊离线账写进 B 摊账本」。
      merchant_id: app.getMerchantId() || null,
      // P2-4：组合支付语义标识改为 'combined'（后端已支持；支付明细仍逐笔记 payments）
      payment_method: this.data.multiPay ? 'combined' : this.data.paymentMethod,
      customer_name: customerName,
      discount_amount: this.data.discountAmount, gross: this.data.grossAmount, payable: payable,
      items: this.data.cart.map(function (item) { return { product_id: item.product_id, sku_id: item.sku_id || null, specification_id: item.specification_id || null, quantity: item.quantity, unit: item.unit, unit_price: item.unit_price }; }),
      // 预订带入的预订单 id：随离线队列持久化（buildPayload 白名单不外发后端），
      // 断网开单后即使页面重建（reLaunch/重进），补传成功仍能回写核销——
      // 修复 2026-11-04：原先只存实例字段，页面销毁后离线单同步成功也无人核销
      preorder_id: this._presetPreorderId || null,
      // 熟客集点抵扣标记：随离线队列持久化（buildPayload 白名单外发后端）
      deduct_points: deductPoints
    };

    // Build payment payload
    if (this.data.multiPay) {
      order.payments = [];
      var split = this.data.paySplit;
      ['wechat', 'cash', 'alipay', 'credit'].forEach(function (m) {
        var amt = Number(split[m] || 0);
        if (amt > 0) order.payments.push({ method: m, amount: amt });
      });
    }

    // Try sync first
    this.setData({ submitting: true });
    var payload = {
      client_id: order.client_id, payment_method: order.payment_method,
      customer_name: order.customer_name || null,
      discount_amount: order.discount_amount, items: order.items,
      deduct_points: order.deduct_points === true
    };
    if (order.payments) payload.payments = order.payments;

    var idempotencyKey = checkoutGuard.generateIdempotencyKey('ord');
    app.request({
      url: '/pos/orders',
      method: 'POST',
      data: payload,
      header: { 'Idempotency-Key': idempotencyKey },
      antiDuplicate: true,
      dupKey: 'order:' + order.client_id
    }).then(function (data) {
      checkoutGuard.release('pos_checkout');
      // 集点回执：后端返回 {earned, points} / {redeemed_points, points_discount, points}
      var loyaltyInfo = data && data.loyalty ? data.loyalty : null;
      var loyaltyText = '';
      if (loyaltyInfo) {
        var parts = [];
        if (loyaltyInfo.redeemed_points) parts.push('用 ' + loyaltyInfo.redeemed_points + ' 点立减 ¥' + fmt.money(loyaltyInfo.points_discount || 0));
        if (loyaltyInfo.earned) parts.push('本次 +' + loyaltyInfo.earned + ' 点');
        if (loyaltyInfo.points != null) parts.push('余 ' + loyaltyInfo.points + ' 点');
        loyaltyText = parts.join(' · ');
      }
      // 小票单号必须用后端签发的 order_no：此前用客户端 client_id 前 8 位拼
      // 「ORD-xxxx」，打印给顾客的单号在订单查询里查不到，售后无法凭票对单。
      var receiptOrderNo = (data && data.order_no)
        || ('ORD-' + (order.client_id ? order.client_id.slice(0, 8).toUpperCase() : Date.now()));
      var receipt = {
        orderNo: receiptOrderNo,
        order_no: receiptOrderNo,
        time: new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' }),
        stall: (app.globalData && app.globalData.merchantName) || '我的摊位',
        customer: customerName || '散客',
        paymentMethod: order.payment_method,
        payment: order.payment_method === 'wechat' ? '微信支付' : order.payment_method === 'cash' ? '现金支付' : order.payment_method === 'credit' ? '客户赊账' : order.payment_method === 'combined' ? '组合支付' : '扫码收银',
        items: self.data.cart.map(function (it) {
          return {
            name: (it.product_name || it.sku_name || '优质生鲜品') + (it.spec_name ? '·' + it.spec_name : ''),
            qty: it.quantity,
            unit: it.unit || '斤',
            price: it.unit_price,
            total: (Number(it.quantity) * Number(it.unit_price)).toFixed(2)
          };
        }),
        gross: self.data.grossAmount,
        discount: self.data.discountAmount,
        payable: payable,
        grossText: fmt.money(self.data.grossAmount),
        discountText: fmt.money(self.data.discountAmount),
        payableText: fmt.money(payable),
        loyaltyText: loyaltyText,
        // 订单暂无真实溯源链路：不再伪造随机溯源码与「检测合格」结论，
        // 小票溯源条（wxml receipt-stamp-wrap）仅在存在真实 traceCode 时渲染
        traceCode: '',
        inspectStatus: ''
      };
      self._keyBuffer = '';
      self._keyJustStarted = true;
      self._presetCustomerName = '';
      self.setData({
        submitting: false,
        cart: [], selectedCartIndex: -1,
        grossAmount: 0,
        discountAmount: 0,
        payableAmount: 0,
        grossText: '0.00',
        discountText: '0.00',
        payableText: '0.00',
        multiPay: false,
        paySplit: {},
        cashReceived: 0, cashChangeText: '0.00', cashBreakdownText: '', cashChangeDue: true,
        // 熟客集点态随单清空：徽标/抵扣不残留到下一单
        loyaltyCustomer: null,
        usePoints: false,
        loyaltyDiscount: 0,
        loyaltyDiscountText: '0.00',
        receiptData: receipt,
        showReceiptModal: true
      });
      wx.showToast({ title: '¥' + order.payable + ' 已入账', icon: 'none' });
      haptic.medium();
      // N9-F1：语音（插件可用时）+ 触觉 + 视觉到账卡，三层降级不阻断收款
      PaymentFeedback.announce(order.payable, function (v) {
        self.setData({ paymentBanner: { amount: v.amount, text: v.text } });
        if (self._paymentBannerTimer) clearTimeout(self._paymentBannerTimer);
        self._paymentBannerTimer = setTimeout(function () {
          self._paymentBannerTimer = null;
          self.setData({ paymentBanner: null });
        }, 2600);
      });
      self._fulfillPreorderAfterSale(); // MOD-26：开单成功才核销预订单
      self.loadData();
    }).catch(function (err) {
      checkoutGuard.release('pos_checkout');
      self.setData({ submitting: false });
      if (err && err.type === 'network_error') {
        // Offline: queue locally（统一走 pos-offline：client_id 去重 + MAX_ITEMS 容量上限，
        // 不再裸写 storage——超 1MB 抛错会变成无提示的未处理异常）
        var enq = posOffline.enqueue(order);
        self._keyBuffer = '';
        self._keyJustStarted = true;
        self._presetCustomerName = '';
        self.setData({ cart: [], selectedCartIndex: -1, grossAmount: 0, discountAmount: 0, payableAmount: 0, grossText: '0.00', discountText: '0.00', payableText: '0.00', multiPay: false, paySplit: {}, cashReceived: 0, cashChangeText: '0.00', cashBreakdownText: '', cashChangeDue: true, pendingCount: self.data.pendingCount + 1, loyaltyCustomer: null, usePoints: false, loyaltyDiscount: 0, loyaltyDiscountText: '0.00' });
        wx.showToast({
          title: enq.dropped > 0
            ? '离线保存（队列已满，最旧 ' + enq.dropped + ' 单被移除）'
            : '离线保存，网络恢复后自动入账',
          icon: 'none'
        });
        haptic.medium();
        self.loadData({ silent: true });
      } else {
        wx.showToast({ title: (err.body && err.body.detail) || '入账失败', icon: 'none' });
      }
    });
  },

  // 补传统一走 utils/pos-offline：个人中心点「同步」也走同一条队列与流程。
  // 无归属旧单的标记、业务失败落 failed、断网停止等语义都收在工具层。
  syncPendingOrders: function () {
    var self = this;
    if (this._syncingPos && this._syncPosPromise) return this._syncPosPromise;
    this._syncingPos = true;
    this._syncPosPromise = posOffline.sync({
      merchantId: app.getMerchantId() || null,
      request: function (options) { return app.request(options); },
      onSynced: function (order) {
        wx.showToast({ title: '离线订单已入账 ¥' + order.payable, icon: 'none' });
        // 预订带入的离线单：preorder_id 随队列持久化，页面重建后仍能回写核销
        if (order && order.preorder_id) {
          // BUG-036：离线补传已按队列 preorder_id 核销，清掉实例字段，
          // 避免 .then 里 _fulfillPreorderAfterSale 再发一次（409 静默但冗余）
          if (order.preorder_id === self._presetPreorderId) self._presetPreorderId = null;
          self._fulfillPreorderById(order.preorder_id);
        }
      },
    }).then(function () {
      self._syncingPos = false;
      self._syncPosPromise = null;
      return self.loadData();
    }).catch(function () {
      self._syncingPos = false;
      self._syncPosPromise = null;
      return self.loadData();
    });
    return this._syncPosPromise;
  },

  retryFailed: function () {
    // BUG-026：收口到 pos-offline 封装（storage 读写带 try/catch 兜底），
    // 且只处理当前商户，不再把其它商户的 failed 单无谓改成 pending。
    posOffline.retryAllFailed(app.getMerchantId() || null);
    this.syncPendingOrders();
  },

  // ── 同步失败离线单：查看原因 / 单笔重试 / 删除坏单 ──
  _refreshFailedOrders: function () {
    var mid = app.getMerchantId() || null;
    var list = posOffline.listFailed(mid).map(function (x) {
      return {
        client_id: x.client_id,
        order_no: '本地-' + String(x.client_id || '').slice(0, 8),
        payableText: fmt.money(x.payable || 0),
        payment: paymentLabel(x.payment_method),
        error: x.error || '未知原因',
      };
    });
    this.setData({ failedOrders: list });
    return list.length;
  },

  openFailedOrders: function () {
    if (!this._refreshFailedOrders()) {
      wx.showToast({ title: '暂无同步失败的订单，可下拉刷新查看最新状态', icon: 'none' });
      return;
    }
    this.setData({ showFailedOrders: true });
  },

  closeFailedOrders: function () { this.setData({ showFailedOrders: false }); },

  retryOneFailed: function (e) {
    var id = e.currentTarget.dataset.id;
    posOffline.retryOne(id);
    this.setData({ showFailedOrders: false });
    this.syncPendingOrders();
  },

  deleteFailedOrder: function (e) {
    var id = e.currentTarget.dataset.id;
    var self = this;
    ui.danger({
      title: '删除这笔离线单？',
      content: '删除后不会入账，也无法恢复。',
      consequence: '月底对账会少这一笔，且无法恢复。',
      confirmText: '删除'
    }).then(function (ok) {
      if (!ok) return;
      posOffline.removeOne(id);
      if (!self._refreshFailedOrders()) self.setData({ showFailedOrders: false });
      self.loadData();
    });
  },

  deleteAllFailed: function () {
    var self = this;
    var mid = app.getMerchantId() || null;
    ui.danger({
      title: '删除全部失败离线单？',
      content: '删除后这些订单不会入账，也无法恢复。',
      consequence: '月底对账会少这些笔，且无法恢复。',
      confirmText: '全部删除'
    }).then(function (ok) {
      if (!ok) return;
      posOffline.removeAllFailed(mid);
      self.setData({ showFailedOrders: false, failedOrders: [] });
      self.loadData();
    });
  },

  // ==================== 挂单 ====================

  holdOrder: function () {
    if (this.data.submitting) return;
    if (!this.data.cart.length) { wx.showToast({ title: '购物车为空', icon: 'none' }); return; }
    var self = this;
    // P2：先选择挂单类型——「普通挂单」直接挂，「赊账挂单」需录入客户名。
    ui.choose({
      title: '挂单方式',
      items: [
        { label: '普通挂单', value: 'normal' },
        { label: '赊账挂单（回头结账）', value: 'credit' }
      ]
    }).then(function (pick) {
      if (!pick) return;
      if (pick.index === 0) { self._submitHold(null); return; }
      // 赊账挂单：复用历史客户快捷选择。
      self._promptCustomerName(function (name) { self._submitHold(name); });
    });
  },

  _submitHold: function (customerName) {
    if (!checkoutGuard.acquire('pos_hold', 3000)) return;
    var self = this;
    this.setData({ submitting: true });
    var payload = {
      items: this.data.cart.map(function (item) { return { product_id: item.product_id, sku_id: item.sku_id || null, specification_id: item.specification_id || null, quantity: item.quantity, unit: item.unit, unit_price: item.unit_price }; }),
      discount_amount: this.data.discountAmount
    };
    // P2：customer_name 走后端 HoldOrderRequest 字段，使赊账挂单可被识别。
    if (customerName) payload.customer_name = customerName;
    app.request({ url: '/pos/orders/hold', method: 'POST', data: payload }).then(function () {
      checkoutGuard.release('pos_hold');
      self.setData({ submitting: false, cart: [], grossAmount: 0, discountAmount: 0, payableAmount: 0, grossText: '0.00', discountText: '0.00', payableText: '0.00' });
      haptic.success();
      wx.showToast({ title: customerName ? '赊账挂单已保存' : '订单已挂起', icon: 'none' });
      self.loadHeldOrders();
    }).catch(function (err) {
      checkoutGuard.release('pos_hold');
      self.setData({ submitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '挂单失败', icon: 'none' });
    });
  },

  toggleHeldOrders: function () {
    this.setData({ showHeld: !this.data.showHeld });
    if (this.data.showHeld) this.loadHeldOrders();
  },

  resumeHeld: function (e) {
    var orderId = e.currentTarget.dataset.id;
    var self = this;
    var order = this.data.heldOrders.find(function (o) { return o.order_id === orderId; });
    if (!order) return;
    var isCredit = order.customer_name && order.customer_name.length > 0;
    ui.choose({
      title: '取回挂单',
      items: [
        { label: '微信收款', value: 'wechat' },
        { label: '现金收款', value: 'cash' },
        { label: '组合支付', value: 'combined' }
      ].concat(isCredit ? [{ label: '继续赊账(' + order.customer_name + ')', value: 'credit' }] : [])
        .concat([{ label: '取消挂单', value: 'cancel', danger: true }])
    }).then(function (pick) {
      if (!pick) return;
      var method = pick.value;
      if (method === 'cancel') {
        app.request({ url: '/pos/orders/' + orderId, method: 'DELETE' }).then(function () {
          haptic.light();
          wx.showToast({ title: '挂单已取消', icon: 'none' });
          self.loadHeldOrders();
        }).catch(function (err) {
          // H2：取消挂单失败不再静默
          var isNet = err && err.type === 'network_error';
          wx.showToast({ title: isNet ? '网络异常，请检查网络后重试' : ((err.body && err.body.detail) || '取消挂单失败'), icon: 'none' });
        });
        return;
      }
      if (method === 'combined') {
        self._resumeWithCombined(orderId, order);
        return;
      }
      self.setData({ submitting: true });
      app.request({ url: '/pos/orders/' + orderId + '/resume', method: 'POST', data: { payment_method: method } }).then(function () {
        self.setData({ submitting: false });
        wx.showToast({ title: '已取回收款 ¥' + order.total_amount, icon: 'none' });
        self.loadHeldOrders(); self.loadData();
      }).catch(function (err) {
        self.setData({ submitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '取单失败', icon: 'none' });
      });
    });
  },

  _resumeWithCombined: function (orderId, order) {
    var self = this;
    var total = money(order.total_amount);
    var payments = [];
    var customerName = (order.customer_name || '').trim();
    var methods = [
      { key: 'wechat', label: '微信' }, { key: 'alipay', label: '支付宝' },
      { key: 'cash', label: '现金' }, { key: 'credit', label: '赊账' }
    ];

    // P2：递归选择支付方式 + 金额，直到剩余为 0 或用户取消。支持 alipay、三段及以上分摊。
    function pickNext(remaining) {
      if (centEquals(remaining, 0)) { submit(); return; }
      ui.choose({
        title: '选择支付方式（剩 ¥' + remaining + '）',
        items: methods.map(function (m) {
          return { label: m.label + '（剩 ¥' + remaining + '）', value: m.key };
        })
      }).then(function (pick) {
        if (!pick) return;
        var method = pick.value;
        if (method === 'credit' && !customerName) {
          // 赊账需先录入客户名
          self._promptCustomerName(function (name) {
            customerName = name;
            promptAmount(method, remaining);
          });
        } else {
          promptAmount(method, remaining);
        }
      });
    }

    function promptAmount(method, remaining) {
      ui.prompt({
        title: methods.find(function (m) { return m.key === method; }).label + '金额',
        placeholder: '最多 ¥' + remaining,
        inputType: 'digit'
      }).then(function (val) {
        if (val === null) return;
        var amt = money(val);
        if (!isFinite(Number(val)) || amt <= 0) { wx.showToast({ title: '金额必须大于0', icon: 'none' }); return; }
        if (amt > remaining + Number.EPSILON) { wx.showToast({ title: '金额超过剩余 ¥' + remaining, icon: 'none' }); return; }
        payments.push({ method: method, amount: amt });
        pickNext(money(remaining - amt));
      });
    }

    function submit() {
      self.setData({ submitting: true });
      var data = { payment_method: 'combined', payments: payments };
      if (customerName) data.customer_name = customerName;
      app.request({ url: '/pos/orders/' + orderId + '/resume', method: 'POST', data: data }).then(function () {
        self.setData({ submitting: false });
        wx.showToast({ title: '已取回收款 ¥' + total, icon: 'none' });
        self.loadHeldOrders(); self.loadData();
      }).catch(function (err) {
        self.setData({ submitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '取单失败', icon: 'none' });
      });
    }

    pickNext(total);
  },

  // ==================== 退款 ====================

  openRefund: function (e) {
    // 修复（MOD-63）：无 order_refund 权限的员工点退款入口直接拦截（此前依赖
    // 提交后 403 toast）
    if (app.hasPermission && !app.hasPermission('order_refund')) {
      wx.showToast({ title: '当前身份无退款权限', icon: 'none' });
      return;
    }
    var orderId = e.currentTarget.dataset.id;
    var order = this.data.records.find(function (r) { return r.order_id === orderId; });
    if (!order) return;
    // 修复（MOD-34②）：failed（同步失败的本地单）没有服务端订单 id，退款请求
    // 用本地 client_id 必 404「订单不存在」——在打开弹窗前拦截，不让用户填完
    // 退款原因后才失败
    if (order.status === 'held' || order.status === 'pending' || order.status === 'cancelled' || order.status === 'failed') {
      wx.showToast({
        title: order.status === 'failed' ? '该单尚未同步成功，请先同步后再退款' : '当前状态不可退款',
        icon: 'none'
      });
      return;
    }
    // P2：进入退款弹窗时立即置 loading，避免用户在没加载到明细时提交整单退款。
    this.setData({
      showRefund: true, refundOrder: order, refundReason: '', refundReturnStock: true,
      refundPartial: false, refundItems: [], refundItemsLoading: true
    });
    // Fetch order details for partial refund support
    var self = this;
    app.request({ url: '/pos/orders/' + orderId }).then(function (data) {
      if (!data || !data.items) {
        self.setData({ refundItemsLoading: false });
        wx.showToast({ title: '订单明细为空，无法部分退款', icon: 'none' });
        return;
      }
      var items = data.items.map(function (it) {
        return {
          item_id: it.item_id || it.id,
          // V6：规格随行回显（订单详情接口已带 specification_name）
          product_name: (it.product_name || ('商品' + it.product_id)) + (it.specification_name ? '·' + it.specification_name : ''),
          quantity: Number(it.quantity) || 0,
          refund_qty: 0,
          unit_price: Number(it.unit_price) || 0,
          unit: it.unit || '斤',
        };
      });
      self.setData({ refundItems: items, refundItemsLoading: false });
    }).catch(function (err) {
      // P2：失败时明确提示并关闭 loading；避免 refundItems 仍为 [] 时用户误点整单退款。
      var isNet = err && err.type === 'network_error';
      self.setData({ refundItemsLoading: false });
      wx.showToast({ title: isNet ? '订单明细加载失败：网络异常' : '订单明细加载失败，请稍后重试', icon: 'none' });
    });
  },

  closeRefund: function () {
    this.setData({ showRefund: false, refundOrder: null, refundReason: '', refundReturnStock: true, refundPartial: false, refundItems: [] });
  },

  inputRefundReason: function (e) { this.setData({ refundReason: e.detail.value }); },
  toggleReturnStock: function () { this.setData({ refundReturnStock: !this.data.refundReturnStock }); },
  toggleRefundPartial: function () {
    this.setData({
      refundPartial: !this.data.refundPartial,
      refundItems: this.data.refundItems.map(function (it) { return Object.assign({}, it, { refund_qty: 0 }); }),
    });
  },
  editRefundQty: function (e) {
    var idx = e.currentTarget.dataset.idx;
    var num = parseFloat(e.detail.value) || 0;
    if (num < 0) num = 0;
    var items = this.data.refundItems.slice();
    if (items[idx]) {
      items[idx] = Object.assign({}, items[idx], { refund_qty: Math.min(num, items[idx].quantity) });
    }
    this.setData({ refundItems: items });
  },

  confirmRefund: function () {
    if (this.data.refundSubmitting) return;
    var self = this;
    var order = this.data.refundOrder;
    var reason = this.data.refundReason.trim();
    if (!reason) { wx.showToast({ title: '请填写退款原因', icon: 'none' }); return; }
    this.setData({ refundSubmitting: true });

    var payload = { reason: reason, return_to_stock: this.data.refundReturnStock };

    // Partial refund: send selected items
    if (this.data.refundPartial) {
      var items = (this.data.refundItems || []).filter(function (it) { return it.refund_qty > 0; });
      if (items.length === 0) {
        self.setData({ refundSubmitting: false });
        wx.showToast({ title: '请填写退款数量', icon: 'none' });
        return;
      }
      payload.items = items.map(function (it) {
        return { item_id: it.item_id, quantity: it.refund_qty, return_to_stock: self.data.refundReturnStock };
      });
    }

    app.request({ url: '/pos/orders/' + order.order_id + '/refund', method: 'POST', data: payload }).then(function (data) {
      self.setData({ refundSubmitting: false, showRefund: false, refundOrder: null, refundPartial: false, refundItems: [] });
      wx.showToast({ title: '已退款 ¥' + data.refunded_amount, icon: 'none' });
      haptic.medium();
      self.loadData();
    }).catch(function (err) {
      self.setData({ refundSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '退款失败', icon: 'none' });
    });
  },

  // ==================== 日结 ====================

  closeDay: function () {
    var self = this;
    if (this.data.submitting) return;
    // P1：日结前提醒未同步离线单，避免漏单入账——离线订单不在对账范围内。
    if (this.data.pendingCount > 0) {
      ui.confirm({
        title: '存在未同步订单',
        content: '有 ' + this.data.pendingCount + ' 笔未同步订单，日结可能遗漏，确定继续？'
      }).then(function (ok) {
        if (ok) self._doCloseDay();
      });
      return;
    }
    this._doCloseDay();
  },

  // P1：实际的日结调用——拆出以便 closeDay 在 pendingCount>0 时先走提醒流程。
  _doCloseDay: function () {
    var self = this;
    var today = cstToday();
    // P1-3 闭环：已日结时按钮语义是「重新日结」= 先重开（解除录入锁定，可补录），
    // 补完再点一次按钮走正常日结（快照重算覆盖）。
    var alreadyClosed = this.data.settlement && this.data.settlement.status === 'closed';
    if (alreadyClosed) {
      ui.confirm({
        title: '重开今日日结',
        content: '重开后今天可以继续记账/开单，补完后请再点「确认今日日结」重新出账。现在重开吗？'
      }).then(function (ok) {
        if (!ok) return;
        self.setData({ submitting: true });
        app.request({ url: '/pos/daily-settlement/' + today + '/reopen', method: 'POST' }).then(function () {
          self.setData({ settlement: null, submitting: false });
          wx.showToast({ title: '已重开，补完再日结', icon: 'none' });
        }).catch(function (err) {
          self.setData({ submitting: false });
          wx.showToast({ title: (err && err.body && err.body.detail) || '重开失败', icon: 'none' });
        });
      });
      return;
    }
    ui.confirm({
      title: '确认日结',
      content: '将按销售、各渠道实收、采购付款、赊账余额生成对账结果。\n注意：日结关闭后，当天将无法再开新订单、退款或挂单取回；如需补录，可点「重开今日日结」。'
    }).then(function (ok) {
      if (!ok) return;
      self.setData({ submitting: true });
      app.request({ url: '/pos/daily-settlement/' + today + '/close', method: 'POST' }).then(function (data) {
        var decorated = self._decorateSettlement(data);
        self.setData({ settlement: decorated, submitting: false });
        wx.showToast({ title: decorated && decorated.isBalanced ? '日结完成，账目平衡' : '日结完成，存在差异', icon: 'none' });
      }).catch(function (err) {
        self.setData({ submitting: false });
        // P1：若后端因日结已锁定返回 409，提示用户当天已日结。
        var detail = (err && err.body && err.body.detail) || '日结失败，请重试';
        wx.showToast({ title: detail, icon: 'none', duration: 2500 });
      });
    });
  },

  viewOrderReceipt: function (e) {
    var item = e.currentTarget.dataset.order;
    if (!item) return;
    var payMethod = item.payment_method || (item.status === 'credit' ? 'credit' : 'wechat');
    var receipt = {
      orderNo: item.order_no || '—',
      order_no: item.order_no || '—',
      time: item.created_at_display || '今日',
      stall: (app.globalData && app.globalData.merchantName) || '我的摊位',
      customer: item.customer_name || '散客',
      paymentMethod: payMethod,
      payment: item.status === 'credit' ? '客户赊账' : (payMethod === 'cash' ? '现金支付' : payMethod === 'combined' ? '组合支付' : payMethod === 'alipay' ? '支付宝支付' : '微信支付'),
      items: (item.items && item.items.length) ? item.items.map(function (it) {
        var qty = Number(it.quantity || 1);
        var price = Number(it.unit_price || 0);
        var tot = it.line_total != null ? Number(it.line_total) : (price * qty);
        return {
          name: (it.product_name || '生鲜品') + (it.specification_name ? '·' + it.specification_name : ''),
          qty: qty,
          unit: it.unit || '斤',
          price: price,
          total: tot.toFixed(2)
        };
      }) : [
        { name: '生鲜果蔬合单', qty: 1, unit: '批', price: Number(item.total_amount || 0), total: Number(item.total_amount || 0).toFixed(2) }
      ],
      gross: Number(item.total_amount || 0) + Number(item.discount_amount || 0),
      discount: item.discount_amount || 0,
      payable: item.total_amount || 0,
      grossText: fmt.money(Number(item.total_amount || 0) + Number(item.discount_amount || 0)),
      discountText: fmt.money(item.discount_amount || 0),
      payableText: fmt.money(item.total_amount || 0),
      // 订单无真实溯源链路时不展示溯源码（伪造码+「快检合格」属虚假合规陈述）
      traceCode: '',
      inspectStatus: ''
    };
    this.setData({ receiptData: receipt, showReceiptModal: true });
    haptic.light();
  },

  closeReceiptModal: function () {
    this.setData({ showReceiptModal: false });
  },

  copyReceiptText: function () {
    var r = this.data.receiptData;
    if (!r) return;
    var lines = [
      '====== ' + (r.stall || '千摊智脑') + ' 电子结账单 ======',
      '凭证单号：' + (r.order_no || '—'),
      '下单时间：' + (r.time || '今日')
    ];
    if (r.customer && r.customer !== '散客') {
      lines.push('客户名称：' + r.customer);
    }
    lines.push('支付方式：' + (r.payment || '微信支付'));
    lines.push('------------------------------');
    if (Array.isArray(r.items)) {
      r.items.forEach(function (it) {
        var itTotal = Number(it.total !== undefined ? it.total : 0).toFixed(2);
        lines.push(it.name + '  ' + it.qty + (it.unit || '') + '  小计 ¥' + itTotal);
      });
    }
    lines.push('------------------------------');
    if (Number(r.discount) > 0) {
      lines.push('整单优惠/抹零：-¥' + Number(r.discount).toFixed(2));
    }
    lines.push('【实收金额】：¥' + Number(r.payable || 0).toFixed(2));
    if (r.traceCode) lines.push('食品安全溯源码：' + r.traceCode);
    lines.push('感谢惠顾，千摊智脑保障食品安全与足额斤两！');
    wx.setClipboardData({
      data: lines.join('\n'),
      success: function () {
        haptic.medium();
        wx.showToast({ title: '小票已复制，可发微信', icon: 'success' });
      }
    });
  },

  // 扩展硬件打印：构建 ESC/POS 58mm/80mm 蓝牙热敏小票指令并经真实 BLE 通道分片下发
  printThermalReceipt: function () {
    var r = this.data.receiptData;
    if (!r) return;
    var self = this;
    haptic.medium();
    var buffer = thermalPrinter.buildReceiptBuffer({
      stallName: (app && app.globalData && app.globalData.currentStall && app.globalData.currentStall.name) || r.stall || '我的摊位',
      orderNo: r.orderNo || r.order_no || ('QT' + Date.now().toString().slice(-8)),
      time: r.time || '',
      operator: '摊主',
      items: (r.items || []).map(function (it) {
        return {
          name: it.name,
          spec: it.qty + (it.unit || '斤'),
          price: Number(it.price || 0),
          quantity: it.qty,
          total: Number(it.total !== undefined ? it.total : 0)
        };
      }),
      totalAmount: Number(r.gross != null ? r.gross : (Number(r.payable || 0) + Number(r.discount || 0))),
      discountAmount: Number(r.discount || 0),
      paidAmount: Number(r.payable || 0),
      payMethod: paymentLabel(r.paymentMethod || 'cash'),
      traceCode: r.traceCode || ''
    }, { paperWidth: 58 });

    function sendWithLoading(loadingTitle, connectFirst) {
      if (self._isUnloaded) return;
      wx.showLoading({ title: loadingTitle, mask: true });
      var task = connectFirst
        ? thermalPrinter.connectPrinter({}).then(function () {
          return thermalPrinter.printReceiptBuffer(buffer, { connectIfNeeded: false });
        })
        : thermalPrinter.printReceiptBuffer(buffer, { connectIfNeeded: true });

      task.then(function () {
        if (self._isUnloaded) return;
        wx.hideLoading();
        haptic.success();
        wx.showToast({ title: '小票已打印 (' + buffer.length + ' 字节)', icon: 'success' });
      }).catch(function (err) {
        if (self._isUnloaded) return;
        wx.hideLoading();
        wx.showToast({ title: (err && err.message) || '未连接蓝牙小票机', icon: 'none' });
      });
    }

    if (thermalPrinter.isConnected()) {
      sendWithLoading('正在蓝牙打印…', false);
      return;
    }

    if (typeof wx.openBluetoothAdapter !== 'function') {
      wx.showToast({ title: '未连接蓝牙小票机', icon: 'none' });
      return;
    }

    if (thermalPrinter.getSavedPrinter()) {
      sendWithLoading('重连小票机打印…', false);
      return;
    }

    ui.confirm({
      title: '未连接蓝牙小票机',
      content: '当前未连接蓝牙热敏小票机，是否搜索并连接附近打印机？',
      confirmText: '搜索连接',
      cancelText: '取消'
    }).then(function (ok) {
      if (self._isUnloaded) return;
      if (!ok) {
        wx.showToast({ title: '未连接蓝牙小票机', icon: 'none' });
        return;
      }
      sendWithLoading('连接蓝牙小票机…', true);
    });
  },

  // ─── 标杆高价值功能：生鲜损耗与保鲜毛利测算器 ───
  openMarginCalc: function () {
    haptic.light();
    this.setData({ showMarginCalc: true });
  },

  closeMarginCalc: function () {
    this.setData({ showMarginCalc: false });
  },

  selectMarginPreset: function (e) {
    var id = e.currentTarget.dataset.id;
    var found = null;
    for (var i = 0; i < marginCalc.PRESET_CATEGORIES.length; i++) {
      if (marginCalc.PRESET_CATEGORIES[i].id === id) {
        found = marginCalc.PRESET_CATEGORIES[i];
        break;
      }
    }
    if (!found) return;
    var form = Object.assign({}, this.data.marginForm, {
      presetId: id,
      lossRate: found.defaultLossRate,
      lossPercent: Math.round(found.defaultLossRate * 100)
    });
    var metrics = marginCalc.calculateMarginMetrics({
      costPrice: form.costPrice,
      lossRate: form.lossRate,
      targetMarginRate: form.targetMarginRate
    });
    haptic.selection();
    this.setData({ marginForm: form, marginMetrics: metrics });
  },

  onMarginCostInput: function (e) {
    var val = e.detail.value;
    var costNum = parseFloat(val) || 0;
    var form = Object.assign({}, this.data.marginForm, { costPrice: val });
    var metrics = marginCalc.calculateMarginMetrics({
      costPrice: costNum,
      lossRate: form.lossRate,
      targetMarginRate: form.targetMarginRate
    });
    this.setData({ marginForm: form, marginMetrics: metrics });
  },

  onMarginLossChange: function (e) {
    var pct = Number(e.detail.value) || 0;
    var rate = pct / 100;
    var form = Object.assign({}, this.data.marginForm, { lossPercent: pct, lossRate: rate, presetId: 'custom' });
    var metrics = marginCalc.calculateMarginMetrics({
      costPrice: parseFloat(form.costPrice) || 0,
      lossRate: rate,
      targetMarginRate: form.targetMarginRate
    });
    this.setData({ marginForm: form, marginMetrics: metrics });
  },

  onMarginTargetChange: function (e) {
    var pct = Number(e.detail.value) || 0;
    var rate = pct / 100;
    var form = Object.assign({}, this.data.marginForm, { targetMarginPercent: pct, targetMarginRate: rate });
    var metrics = marginCalc.calculateMarginMetrics({
      costPrice: parseFloat(form.costPrice) || 0,
      lossRate: form.lossRate,
      targetMarginRate: rate
    });
    this.setData({ marginForm: form, marginMetrics: metrics });
  },

  copyMarginPrice: function () {
    var text = '保本底价: ¥' + this.data.marginMetrics.breakevenText + ' | 建议售价: ¥' + this.data.marginMetrics.suggestedText + ' | 晚市清仓保本线: ¥' + this.data.marginMetrics.clearanceText;
    wx.setClipboardData({
      data: text,
      success: function () {
        wx.showToast({ title: '测算结果已复制', icon: 'success' });
      }
    });
  },

  // ─── 标杆高价值功能：离线/立牌聚合收款码展示卡 ───
  openOfflineQr: function () {
    haptic.medium();
    this.setData({ showOfflineQr: true });
  },

  closeOfflineQr: function () {
    this.setData({ showOfflineQr: false });
  }
});
