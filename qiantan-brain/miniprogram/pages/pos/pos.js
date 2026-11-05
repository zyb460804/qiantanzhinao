var app = getApp();
var offlineSync = require('../../utils/offline-sync');
var posOffline = require('../../utils/pos-offline');
var TimeFormat = require('../../utils/time-format'); // QA2-15：UTC ISO → CST「MM-DD HH:mm」
var skinBehavior = require('../../utils/skin-behavior');
// P1 优化：展示层金额千分位（fmt.money）+ 价格异常判定（fmt.isAbnormalPrice）。
// 注意：结算/金额计算仍用下方本地 money()（四舍五入到分），fmt 只生成 *Text 展示字段。
var fmt = require('../../utils/format');
var haptic = require('../../utils/haptic');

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
  data: {
    skin: 'noon', loading: true, submitting: false,
    products: [], cart: [], grossAmount: 0, discountAmount: 0, payableAmount: 0,
    // P1 优化：金额千分位展示字段（与上方数值字段一一对应，WXML 只绑 *Text）
    grossText: '0.00', discountText: '0.00', payableText: '0.00',
    // P1-3：商品搜索词 + 可售总数（products 只承载当前渲染的分页子集）
    productQuery: '', productTotal: 0,
    productViewMode: 'grid', // 'grid' (宫格触控) | 'scroll' (横滑列表)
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
    // 退款弹窗
    showRefund: false, refundOrder: null, refundReason: '', refundReturnStock: true, refundSubmitting: false,
    refundPartial: false, refundItems: [], refundItemsLoading: false,
    // 网络/加载错误态（P2：网络/空态/错误反馈）
    loadError: false, networkOnline: true,
    // 赊账客户历史（P2：赊账客户名输入，最多 5 条，加「其他」共 6 条不超 wx.showActionSheet 上限）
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
    receiptData: null
  },

  onLoad: function () {
    // 页面级网络恢复监听（P2）：网络从断→通时，若停留在 pos 页则自动重放离线订单。
    var self = this;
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
    if (this._netListener) wx.offNetworkStatusChange(this._netListener);
    this._netListener = null;
    // P1-3：清掉搜索防抖计时器，避免卸载后 setData。
    if (this._searchTimer) { clearTimeout(this._searchTimer); this._searchTimer = null; }
    if (this._orderKwTimer) { clearTimeout(this._orderKwTimer); this._orderKwTimer = null; }
    // 撤销气泡 3 秒倒计时同样要清（对照 finance.js onUnload），避免页面销毁后仍在后台 setData
    if (this._undoTimer) { clearInterval(this._undoTimer); this._undoTimer = null; }
    // BUG-005：页面卸载时断开蓝牙秤并注销全局监听，避免回调叠加/泄漏
    try { require('../../utils/ble-scale').disconnect(); } catch (e) {}
  },

  onShow: function () {
    this.applySkin(app.resolveSkin());
    // 修复（MOD-63）：权限敏感入口按角色显隐——日结 close/reopen（daily_settle）
    // 此前对无权限员工可见可点，点了才吃 403（退款入口走 openRefund 内部门）
    this.setData({
      canSettle: app.hasPermission && app.hasPermission('daily_settle'),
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
  },

  // 错误态文案引导「下拉重试」，配置与处理器必须成对
  onPullDownRefresh: function () {
    this.syncPendingOrders();
    this.loadData().then(function () { wx.stopPullDownRefresh(); });
  },

  // 空态/错误态点按重试（空态区整体可点）：收银高峰下拉刷新不如直接点一下快；
  // 非错误态（加载中/正常空态）点按不动作
  retryLoad: function () {
    if (this.data.loadError && !this.data.loading) this.loadData();
  },

  // ==================== 数据加载 ====================

  loadData: function () {
    var self = this;
    this.setData({ loading: true, loadError: false });
    return Promise.all([
      app.request({ url: '/inventory/current' }),
      app.request({ url: this.fetchOrdersUrl() })
    ]).then(function (res) {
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
          priceText: '¥' + fmt.money(finalPrice),
          priceWarn: fmt.isAbnormalPrice(finalPrice, item.avg_cost),
          price_is_promotion: item.promotion_price !== null && item.promotion_price !== undefined,
          price_is_estimated: (item.sale_price === null || item.sale_price === undefined) && (item.own_sku_price === null || item.own_sku_price === undefined) && !item.default_sale_price,
        });
      });
      // P1-3：全量商品存实例字段（不进 setData），渲染层只拿「过滤后前 100 条」。
      self._allProducts = products;
      self._applyProductList();
      self._updateFrequentProducts();
      self.setData({ records: self.mergePendingRecords(res[1] || []), loading: false, loadError: false });
      // 商品数据就绪后再消费预订交接（失败时保留到下次进入，避免预订商品静默丢失）
      self._consumePosPreset();
    }).catch(function (err) {
      // P2：区分网络错误与业务错误，避免把「无网络」误显示为「暂无库存」。
      var isNet = err && err.type === 'network_error';
      self._allProducts = [];
      self._applyProductList();
      self.setData({ loading: false, loadError: true, records: self.mergePendingRecords([]) });
      wx.showToast({ title: isNet ? '网络异常，请检查网络后重试' : '加载商品失败', icon: 'none' });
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
    // 置空推迟到成功入车后；下面两个失败分支 return 时交接数据仍在。

    var product = null;
    (this._allProducts || []).forEach(function (p) {
      if (!product && p.sku_id === preset.sku_id) product = p;
    });
    if (!product) {
      wx.showToast({ title: '预订商品已售罄或下架，请手动添加', icon: 'none', duration: 2500 });
      return;
    }

    var stock = Number(product.current_qty) || 0;
    var qty = Number(preset.quantity) || 1;
    if (qty > stock) {
      qty = stock;
      wx.showToast({ title: '库存只剩 ' + stock + product.unit + '，已按库存带入', icon: 'none', duration: 2500 });
    }
    if (qty <= 0) {
      wx.showToast({ title: '预订商品暂无可售库存，请手动处理', icon: 'none', duration: 2500 });
      return;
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
      var list = resp.data || [];
      var meta = resp.meta || {};
      var total = typeof meta.total === 'number' ? meta.total : null;
      self.setData({
        records: self.mergePendingRecords(list),
        orderTotal: total,
        orderHasMore: total != null && list.length < total,
      });
    }).catch(function () {
      wx.showToast({ title: '订单加载失败', icon: 'none' });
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

  onOrderDateStart: function (e) { this._applyCustomRange({ orderStart: e.detail.value }); },
  onOrderDateEnd: function (e) { this._applyCustomRange({ orderEnd: e.detail.value }); },
  _applyCustomRange: function (patch) {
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

  /** 一键接单：选收款方式 → customer-confirm（扣库存转 pending）→ 既有 /pay 收款 */
  confirmCustomerOrder: function (e) {
    var orderId = e.currentTarget.dataset.id;
    var self = this;
    var order = this.data.customerOrders.find(function (o) { return o.order_id === orderId; });
    if (!order) return;
    wx.showActionSheet({
      itemList: ['微信收款', '现金收款', '组合支付', '拒绝该单'],
      success: function (r) {
        if (r.tapIndex === 3) {
          self._rejectCustomerOrder(order);
          return;
        }
        var method = r.tapIndex === 0 ? 'wechat' : r.tapIndex === 1 ? 'cash' : 'combined';
        self.setData({ submitting: true });
        // 第一步：确认接单（扣批次库存 + 转 pending）
        app.request({
          url: '/pos/orders/' + orderId + '/customer-confirm', method: 'POST', data: {}
        }).then(function () {
          // 第二步：沿用既有收款流程（组合支付走多段选择，见 _resumeWithCombined）
          if (method === 'combined') {
            self.setData({ submitting: false });
            self._customerOrderWithCombined(orderId, order);
            return;
          }
          return app.request({
            url: '/pos/orders/' + orderId + '/pay', method: 'POST',
            data: { amount: Number(order.total_amount), method: method }
          }).then(function () {
            self.setData({ submitting: false });
            wx.showToast({ title: '已收款 ¥' + order.total_amount, icon: 'success' });
            self.loadCustomerOrders(); self.loadData();
          });
        }).catch(function (err) {
          self.setData({ submitting: false });
          self.loadCustomerOrders();  // 409（库存不足/日结锁）后列表状态可能已变
          wx.showToast({ title: (err.body && err.body.detail) || '接单失败', icon: 'none' });
        });
      }
    });
  },

  _rejectCustomerOrder: function (order) {
    var self = this;
    wx.showModal({
      title: '拒绝该自助单',
      content: '订单 ' + order.order_no + ' 将作废并通知顾客「摊主未接单」，确认拒绝？',
      confirmColor: '#d93a2b',
      success: function (r) {
        if (!r.confirm) return;
        app.request({
          url: '/pos/orders/' + order.order_id + '/customer-reject', method: 'POST', data: {}
        }).then(function () {
          wx.showToast({ title: '已拒绝该单', icon: 'none' });
          self.loadCustomerOrders(); self.loadData();
        }).catch(function (err) {
          wx.showToast({ title: (err.body && err.body.detail) || '拒绝失败', icon: 'none' });
        });
      }
    });
  },

  /** 自助单组合支付：与挂单取单 _resumeWithCombined 同款分段选择，落到既有 /pay */
  _customerOrderWithCombined: function (orderId, order) {
    var self = this;
    var total = money(order.total_amount);
    var payments = [];
    var methods = [
      { key: 'wechat', label: '微信' }, { key: 'alipay', label: '支付宝' }, { key: 'cash', label: '现金' }
    ];
    function pickNext(remaining) {
      if (centEquals(remaining, 0)) { submit(); return; }
      wx.showActionSheet({
        itemList: methods.map(function (m) { return m.label + '（剩 ¥' + remaining + '）'; }),
        success: function (r) {
          promptAmount(methods[r.tapIndex].key, remaining);
        }
      });
    }
    function promptAmount(method, remaining) {
      wx.showModal({
        title: methods.find(function (m) { return m.key === method; }).label + '金额',
        editable: true, placeholderText: '最多 ¥' + remaining,
        success: function (r) {
          if (!r.confirm) return;
          var amt = money(r.content);
          if (!isFinite(Number(r.content)) || amt <= 0) { wx.showToast({ title: '金额必须大于0', icon: 'none' }); return; }
          if (amt > remaining + Number.EPSILON) { wx.showToast({ title: '金额超过剩余 ¥' + remaining, icon: 'none' }); return; }
          payments.push({ method: method, amount: amt });
          pickNext(money(remaining - amt));
        }
      });
    }
    function submit() {
      self.setData({ submitting: true });
      app.request({
        url: '/pos/orders/' + orderId + '/pay', method: 'POST',
        data: { payments: payments, amount: total }
      }).then(function () {
        self.setData({ submitting: false });
        wx.showToast({ title: '已收款 ¥' + total, icon: 'success' });
        self.loadCustomerOrders(); self.loadData();
      }).catch(function (err) {
        self.setData({ submitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '收款失败', icon: 'none' });
      });
    }
    pickNext(total);
  },

  // P1：回显今日日结状态。后端 GET /pos/daily-settlement/{date} 在未日结时返回 status=open 的实时统计，
  // 已日结时返回 status=closed。setData 后 WXML 按钮会切换为「重新日结」，避免误覆盖。
  loadSettlement: function () {
    var self = this;
    var today = cstToday();
    // silentError：403/失败不弹全局 toast（辅助回显，静默降级）
    app.request({ url: '/pos/daily-settlement/' + today, silentError: true }).then(function (data) {
      if (!data) return;
      // 已关闭则回填；status=open 时不预填 settlement，避免按钮文案歧义。
      if (data.status === 'closed') {
        data.isBalanced = Math.abs(data.diff_amount || 0) < 0.005;
        self.setData({ settlement: data });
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
      wx.showActionSheet({
        itemList: recents.concat(['其他（手输）']),
        success: function (r) {
          if (r.tapIndex < recents.length) { self._loadLoyaltyCustomer(recents[r.tapIndex]); return; }
          self._promptLoyaltyManualName();
        },
        fail: function () { /* 用户取消 */ }
      });
    } else {
      this._promptLoyaltyManualName();
    }
  },

  _promptLoyaltyManualName: function () {
    var self = this;
    wx.showModal({
      title: '熟客名称', editable: true, placeholderText: '例如：老陈',
      success: function (r) {
        if (r.confirm && String(r.content || '').trim()) self._loadLoyaltyCustomer(String(r.content).trim());
      }
    });
  },

  _loadLoyaltyCustomer: function (name) {
    var self = this;
    app.request({ url: '/loyalty/' + encodeURIComponent(name), silentError: true }).then(function (info) {
      if (!info) { wx.showToast({ title: '集点查询失败', icon: 'none' }); return; }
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
      wx.showToast({ title: '集点查询失败', icon: 'none' });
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
      wx.showModal({ title: '设置售价', editable: true, placeholderText: '请输入每' + product.unit + '售价', success: function (r) {
        var price = Number(r.content);
        // X16：售价合法区间与后端口径对齐为 (0, 1000000]（0 与 100 万均不含/含边界——
        // 后端为 0~100 万含上界，原前端只校验 >0、无上限，边界提示不一致）。
        // 校验失败只弹这一个 toast，且不加购、不发 PUT（_persistSkuPrice 的后端错误
        // 兜底 toast 与 app 层 422 toast 由此不再触发，消除双 toast）；
        // NaN/Infinity 不满足区间条件，同样落到此提示分支。
        if (r.confirm && price > 0 && price <= 1000000) {
          // P2：弹框输入的售价同步写回 SKU 档案，避免下次加购重复输入。
          self._persistSkuPrice(product, price);
          self.addToCart(product, price);
        } else if (r.confirm) wx.showToast({ title: '售价需大于0且不超过100万', icon: 'none' });
      }});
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

  addToCart: function (product, price) {
    var cart = this.data.cart.slice();
    var found = -1;
    for (var i = 0; i < cart.length; i++) if (cart[i].product_id === product.product_id) found = i;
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
      cart.push({ product_id: product.product_id, sku_id: product.sku_id, product_name: product.sku_name || product.product_name, quantity: initQty, max_qty: product.current_qty, unit: product.unit, unit_price: money(price), avg_cost: product.avg_cost });
    }
    this.updateCart(cart);
    haptic.light();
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
    cart[index].quantity = nextQty;
    if (cart[index].quantity <= 0) {
      cart.splice(index, 1);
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
    wx.showModal({ title: item.product_name + '称重', editable: true, placeholderText: '输入数量（' + item.unit + '）', content: String(item.quantity), success: function (r) {
      var qty = Number(r.content);
      if (r.confirm && qty > Number(item.max_qty)) { wx.showToast({ title: '不能超过当前库存 ' + item.max_qty + item.unit, icon: 'none' }); return; }
      if (r.confirm && qty > 0) { var cart = self.data.cart.slice(); cart[index].quantity = money(qty); self.updateCart(cart); }
    }});
  },

  updateCart: function (cart) {
    var gross = 0;
    cart.forEach(function (item) {
      item.line_total = money(item.quantity * item.unit_price);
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
    wx.showModal({
      title: '自定实收现金额',
      editable: true,
      placeholderText: '请输入顾客付的现金额',
      content: String(self.data.cashReceived || ''),
      success: function (r) {
        if (r.confirm) {
          var val = Number(r.content) || 0;
          if (val > 0) {
            self.setData({ cashReceived: val });
            self._recalcCashChange(self.data.payableAmount, val);
          }
        }
      }
    });
  },

  clearCashReceived: function () {
    this.setData({ cashReceived: 0, cashChangeText: '0.00', cashBreakdownText: '' });
    try { var haptic = require('../../utils/haptic'); haptic.light(); } catch (err) {}
  },

  _recalcCashChange: function (payable, received) {
    var rec = received !== undefined ? received : this.data.cashReceived;
    if (!rec) {
      this.setData({ cashChangeText: '0.00', cashBreakdownText: '' });
      return;
    }
    var payableAmt = Number(payable) || 0;
    var diff = Math.round((rec - payableAmt) * 100) / 100;
    var absDiff = Math.abs(diff);

    // 零钱配钞速算器算法
    var breakdown = [];
    if (diff > 0) {
      var rem = diff;
      var notes = [
        { lab: '50元', v: 50, unit: '张' },
        { lab: '20元', v: 20, unit: '张' },
        { lab: '10元', v: 10, unit: '张' },
        { lab: '5元', v: 5, unit: '张' },
        { lab: '1元', v: 1, unit: '枚' },
        { lab: '5角', v: 0.5, unit: '枚' },
        { lab: '1角', v: 0.1, unit: '枚' },
      ];
      notes.forEach(function (n) {
        var count = Math.floor(rem / n.v);
        if (count > 0) {
          breakdown.push(n.lab + '×' + count + n.unit);
          rem = Math.round((rem - count * n.v) * 100) / 100;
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
    if (found) {
      this.addToCart(found, found.sale_price || found.price);
      this._recordProductTap(found);
    }
  },

  copyCreditReminder: function (e) {
    var item = e.currentTarget.dataset.order;
    if (!item) return;
    var stall = app.globalData.merchantName || '千摊小铺';
    var customer = item.customer_name || '客户';
    var text = '【' + stall + ' 经营对账单】\n尊敬的 ' + customer + '：\n您于 ' + (item.created_at_display || '近期') + ' 在本铺有 1 笔赊账消费，单号 ' + item.order_no + '，金额 ¥' + item.total_amount + '。\n如有疑问请随时核对，祝您生活愉快！';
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
    wx.showModal({ title: '整单优惠', editable: true, content: String(this.data.discountAmount), placeholderText: '输入优惠金额', success: function (r) {
      var value = money(r.content);
      if (r.confirm && value >= 0 && value <= self.data.grossAmount) {
        self.setData({ discountAmount: value, discountText: fmt.money(value) });
        self._refreshTotals();
      }
      else if (r.confirm) wx.showToast({ title: '优惠金额不合法', icon: 'none' });
    }});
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
    wx.showModal({ title: paymentLabel(method) + '金额', editable: true, content: String(current), placeholderText: '输入金额', success: function (r) {
      var val = money(r.content);
      // M6：isFinite 拦截 NaN/Infinity（money(1e999)=Infinity 原可通过 val>=0 校验），金额上界 1000 万
      if (r.confirm && isFinite(val) && val >= 0 && val <= 1e7) { var split = Object.assign({}, self.data.paySplit); split[method] = val; self.setData({ paySplit: split }); }
      else if (r.confirm) { wx.showToast({ title: '请输入有效金额（不超过1000万）', icon: 'none' }); }
    }});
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

  checkout: function () {
    if (!this.data.cart.length || this.data.submitting) return;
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
    app.request({
      url: '/ops/customers/check-credit', method: 'POST',
      data: { customer_name: customerName, amount: amount },
      silentError: true,
    }).then(function (res) {
      if (!res || res.allowed) { self.doCheckout(customerName); return; }
      var lines = [(res.reason || '该客户暂不符合赊账条件') + '。'];
      if (res.credit_limit != null) {
        lines.push('当前欠款 ¥' + fmt.money(res.current_balance || 0) + ' · 额度 ¥' + fmt.money(res.credit_limit));
      }
      lines.push('仍要赊这笔吗？');
      wx.showModal({
        title: '赊账提醒',
        content: lines.join('\n'),
        confirmText: '仍要赊账',
        cancelText: '取消',
        success: function (r) { if (r.confirm) self.doCheckout(customerName); },
      });
    }).catch(function () {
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
      wx.showActionSheet({
        itemList: recents.concat(['其他（手输）']),
        success: function (r) {
          if (r.tapIndex < recents.length) { cb(recents[r.tapIndex]); return; }
          // 选「其他」：进入手输流程
          self._promptManualCustomerName(cb, presetName);
        },
        fail: function () {
          // 用户取消 ActionSheet 时回退到手输，避免阻塞赊账开单。
          self._promptManualCustomerName(cb, presetName);
        }
      });
    } else {
      self._promptManualCustomerName(cb, presetName);
    }
  },

  _promptManualCustomerName: function (cb, presetName) {
    wx.showModal({
      title: '赊账客户', editable: true, placeholderText: '例如：张记饭店',
      content: presetName || '',
      success: function (r) {
        if (r.confirm && String(r.content || '').trim()) cb(String(r.content).trim());
      }
    });
  },

  doCheckout: function (customerName) {
    var self = this;
    var payable = this.data.payableAmount;

    if (this.data.multiPay) {
      // Validate combined payment total
      var split = this.data.paySplit;
      var totalSplit = money((Number(split.wechat) || 0) + (Number(split.cash) || 0) + (Number(split.alipay) || 0) + (Number(split.credit) || 0));
      // P2：金额精度——严格按整数分匹配，避免容差累积。
      if (!centEquals(totalSplit, payable)) {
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
      items: this.data.cart.map(function (item) { return { product_id: item.product_id, sku_id: item.sku_id || null, quantity: item.quantity, unit: item.unit, unit_price: item.unit_price }; }),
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

    app.request({ url: '/pos/orders', method: 'POST', data: payload }).then(function (data) {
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
      var receipt = {
        order_no: 'ORD-' + (order.client_id ? order.client_id.slice(0, 8).toUpperCase() : Date.now()),
        time: new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' }),
        stall: (app.globalData && app.globalData.merchantName) || '千摊智脑 · 智慧生鲜示范摊',
        customer: customerName || '散客',
        payment: order.payment_method === 'wechat' ? '微信支付' : order.payment_method === 'cash' ? '现金支付' : order.payment_method === 'credit' ? '客户赊账' : order.payment_method === 'combined' ? '组合支付' : '扫码收银',
        items: self.data.cart.map(function (it) {
          return {
            name: it.product_name || it.sku_name || '优质生鲜品',
            qty: it.quantity,
            unit: it.unit || '斤',
            price: it.unit_price,
            total: (Number(it.quantity) * Number(it.unit_price)).toFixed(2)
          };
        }),
        gross: self.data.grossAmount,
        discount: self.data.discountAmount,
        payable: payable,
        loyaltyText: loyaltyText,
        // 订单暂无真实溯源链路：不再伪造随机溯源码与「检测合格」结论，
        // 小票溯源条（wxml receipt-stamp-wrap）仅在存在真实 traceCode 时渲染
        traceCode: '',
        inspectStatus: ''
      };
      self.setData({
        submitting: false,
        cart: [],
        grossAmount: 0,
        discountAmount: 0,
        payableAmount: 0,
        grossText: '0.00',
        discountText: '0.00',
        payableText: '0.00',
        multiPay: false,
        paySplit: {},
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
      self._fulfillPreorderAfterSale(); // MOD-26：开单成功才核销预订单
      self.loadData();
    }).catch(function (err) {
      self.setData({ submitting: false });
      if (err && err.type === 'network_error') {
        // Offline: queue locally（统一走 pos-offline：client_id 去重 + MAX_ITEMS 容量上限，
        // 不再裸写 storage——超 1MB 抛错会变成无提示的未处理异常）
        var enq = posOffline.enqueue(order);
        self.setData({ cart: [], grossAmount: 0, discountAmount: 0, payableAmount: 0, grossText: '0.00', discountText: '0.00', payableText: '0.00', multiPay: false, paySplit: {}, pendingCount: self.data.pendingCount + 1, loyaltyCustomer: null, usePoints: false, loyaltyDiscount: 0, loyaltyDiscountText: '0.00' });
        wx.showToast({
          title: enq.dropped > 0
            ? '离线保存（队列已满，最旧 ' + enq.dropped + ' 单被移除）'
            : '离线保存，网络恢复后自动入账',
          icon: 'none'
        });
        haptic.medium();
      self.loadData();
      } else {
        wx.showToast({ title: (err.body && err.body.detail) || '入账失败', icon: 'none' });
      }
    });
  },

  // 补传统一走 utils/pos-offline：个人中心点「同步」也走同一条队列与流程。
  // 无归属旧单的标记、业务失败落 failed、断网停止等语义都收在工具层。
  syncPendingOrders: function () {
    var self = this;
    if (this._syncingPos) return;
    this._syncingPos = true;
    posOffline.sync({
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
      // MOD-26：在线场景兜底（同页实例内字段还在时按实例字段核销）
      self._fulfillPreorderAfterSale();
      self.loadData();
    }).catch(function () {
      self._syncingPos = false;
      self.loadData();
    });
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
      wx.showToast({ title: '没有同步失败的订单', icon: 'none' });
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
    wx.showModal({
      title: '删除这笔离线单？',
      content: '删除后不会入账，也无法恢复。',
      confirmText: '删除', confirmColor: '#d93a2b',
      success: function (r) {
        if (!r.confirm) return;
        posOffline.removeOne(id);
        if (!self._refreshFailedOrders()) self.setData({ showFailedOrders: false });
        self.loadData();
      },
    });
  },

  deleteAllFailed: function () {
    var self = this;
    var mid = app.getMerchantId() || null;
    wx.showModal({
      title: '删除全部失败离线单？',
      content: '删除后这些订单不会入账，也无法恢复。',
      confirmText: '全部删除', confirmColor: '#d93a2b',
      success: function (r) {
        if (!r.confirm) return;
        posOffline.removeAllFailed(mid);
        self.setData({ showFailedOrders: false, failedOrders: [] });
        self.loadData();
      },
    });
  },

  // ==================== 挂单 ====================

  holdOrder: function () {
    if (this.data.submitting) return;
    if (!this.data.cart.length) { wx.showToast({ title: '购物车为空', icon: 'none' }); return; }
    var self = this;
    // P2：先选择挂单类型——「普通挂单」直接挂，「赊账挂单」需录入客户名。
    wx.showActionSheet({
      itemList: ['普通挂单', '赊账挂单（回头结账）'],
      success: function (r) {
        if (r.tapIndex === 0) { self._submitHold(null); return; }
        // 赊账挂单：复用历史客户快捷选择。
        self._promptCustomerName(function (name) { self._submitHold(name); });
      },
      fail: function () { /* 用户取消 */ }
    });
  },

  _submitHold: function (customerName) {
    var self = this;
    this.setData({ submitting: true });
    var payload = {
      items: this.data.cart.map(function (item) { return { product_id: item.product_id, sku_id: item.sku_id || null, quantity: item.quantity, unit: item.unit, unit_price: item.unit_price }; }),
      discount_amount: this.data.discountAmount
    };
    // P2：customer_name 走后端 HoldOrderRequest 字段，使赊账挂单可被识别。
    if (customerName) payload.customer_name = customerName;
    app.request({ url: '/pos/orders/hold', method: 'POST', data: payload }).then(function () {
      self.setData({ submitting: false, cart: [], grossAmount: 0, discountAmount: 0, payableAmount: 0, grossText: '0.00', discountText: '0.00', payableText: '0.00' });
      wx.showToast({ title: customerName ? '赊账挂单已保存' : '订单已挂起', icon: 'none' });
      self.loadHeldOrders();
    }).catch(function (err) {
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
    wx.showActionSheet({
      itemList: ['微信收款', '现金收款', '组合支付'].concat(isCredit ? ['继续赊账(' + order.customer_name + ')'] : []).concat(['取消挂单']),
      success: function (r) {
        var method = r.tapIndex === 0 ? 'wechat' : r.tapIndex === 1 ? 'cash' : r.tapIndex === 2 ? 'combined' : r.tapIndex === 3 && isCredit ? 'credit' : 'cancel';
        if (method === 'cancel') {
          app.request({ url: '/pos/orders/' + orderId, method: 'DELETE' }).then(function () {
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
      }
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
      wx.showActionSheet({
        itemList: methods.map(function (m) { return m.label + '（剩 ¥' + remaining + '）'; }),
        success: function (r) {
          var method = methods[r.tapIndex].key;
          if (method === 'credit' && !customerName) {
            // 赊账需先录入客户名
            self._promptCustomerName(function (name) {
              customerName = name;
              promptAmount(method, remaining);
            });
          } else {
            promptAmount(method, remaining);
          }
        }
      });
    }

    function promptAmount(method, remaining) {
      wx.showModal({
        title: methods.find(function (m) { return m.key === method; }).label + '金额',
        editable: true, placeholderText: '最多 ¥' + remaining,
        success: function (r) {
          if (!r.confirm) return;
          var amt = money(r.content);
          if (!isFinite(Number(r.content)) || amt <= 0) { wx.showToast({ title: '金额必须大于0', icon: 'none' }); return; }
          if (amt > remaining + Number.EPSILON) { wx.showToast({ title: '金额超过剩余 ¥' + remaining, icon: 'none' }); return; }
          payments.push({ method: method, amount: amt });
          pickNext(money(remaining - amt));
        }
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
          product_name: it.product_name || ('商品' + it.product_id),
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
      wx.showModal({
        title: '存在未同步订单',
        content: '有 ' + this.data.pendingCount + ' 笔未同步订单，日结可能遗漏，确定继续？',
        success: function (r) {
          if (r.confirm) self._doCloseDay();
        }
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
      wx.showModal({
        title: '重开今日日结',
        content: '重开后今天可以继续记账/开单，补完后请再点「确认今日日结」重新出账。现在重开吗？',
        success: function (r) {
          if (!r.confirm) return;
          self.setData({ submitting: true });
          app.request({ url: '/pos/daily-settlement/' + today + '/reopen', method: 'POST' }).then(function () {
            self.setData({ settlement: null, submitting: false });
            wx.showToast({ title: '已重开，补完再日结', icon: 'none' });
          }).catch(function (err) {
            self.setData({ submitting: false });
            wx.showToast({ title: (err && err.body && err.body.detail) || '重开失败', icon: 'none' });
          });
        }
      });
      return;
    }
    wx.showModal({
      title: '确认日结',
      content: '将按销售、各渠道实收、采购付款、赊账余额生成对账结果。\n注意：日结关闭后，当天将无法再开新订单、退款或挂单取回；如需补录，可点「重开今日日结」。',
      success: function (r) {
        if (!r.confirm) return;
        self.setData({ submitting: true });
        app.request({ url: '/pos/daily-settlement/' + today + '/close', method: 'POST' }).then(function (data) {
          // WXML 不支持调用 Math.abs,在 JS 中预计算布尔值再绑定
          var isBalanced = Math.abs(data.diff_amount || 0) < 0.005;
          data.isBalanced = isBalanced;
          self.setData({ settlement: data, submitting: false });
          wx.showToast({ title: isBalanced ? '日结完成，账目平衡' : '日结完成，存在差异', icon: 'none' });
        }).catch(function (err) {
          self.setData({ submitting: false });
          // P1：若后端因日结已锁定返回 409，提示用户当天已日结。
          var detail = (err && err.body && err.body.detail) || '日结失败，请重试';
          wx.showToast({ title: detail, icon: 'none', duration: 2500 });
        });
      }
    });
  },

  viewOrderReceipt: function (e) {
    var item = e.currentTarget.dataset.order;
    if (!item) return;
    var receipt = {
      order_no: item.order_no || ('ORD-' + (item.order_id ? item.order_id.slice(0, 8).toUpperCase() : '20261023')),
      time: item.created_at_display || '今日',
      stall: (app.globalData && app.globalData.merchantName) || '千摊智脑 · 智慧生鲜示范摊',
      customer: item.customer_name || '散客',
      payment: item.status === 'credit' ? '客户赊账' : (item.payment_method === 'cash' ? '现金支付' : item.payment_method === 'combined' ? '组合支付' : '微信支付'),
      items: (item.items && item.items.length) ? item.items.map(function (it) {
        return {
          name: it.product_name || '生鲜品',
          qty: it.quantity || 1,
          unit: it.unit || '斤',
          total: Number(it.line_total || it.unit_price || item.total_amount).toFixed(2)
        };
      }) : [
        { name: '生鲜果蔬合单', qty: 1, unit: '批', total: Number(item.total_amount).toFixed(2) }
      ],
      gross: item.total_amount,
      discount: item.discount_amount || 0,
      payable: item.total_amount,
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
      '====== ' + r.stall + ' ======',
      '凭证单号：' + r.order_no,
      '下单时间：' + r.time,
      '支付方式：' + r.payment,
      '------------------------------'
    ];
    r.items.forEach(function (it) {
      lines.push(it.name + '  ' + it.qty + (it.unit || '') + '  小计 ¥' + it.total);
    });
    lines.push('------------------------------');
    if (r.discount > 0) lines.push('整单优惠/抹零：-¥' + r.discount);
    lines.push('【实收金额】：¥' + r.payable);
    if (r.traceCode) lines.push('食品安全溯源码：' + r.traceCode);
    lines.push('感谢惠顾，千摊智脑智慧农贸系统保障食品安全！');
    wx.setClipboardData({
      data: lines.join('\n'),
      success: function () {
        wx.showToast({ title: '小票已复制，可发微信', icon: 'success' });
      }
    });
  }
});
