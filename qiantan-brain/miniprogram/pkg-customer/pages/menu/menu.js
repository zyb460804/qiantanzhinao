/**
 * 顾客扫码自助点单 — 菜单页（免登录）
 *
 * 入口：摊位点单二维码（普通链接二维码 → 本页），支持 options.q 解析
 * （与 pages/trace/trace.js 同款合规路径）与直达参数 code。
 * 流程：浏览当日在售菜单 → 选品提量 → 提交『待确认订单』（不付款，
 * 摊主确认后到摊前当面收款）→ 跳转下单结果页轮询状态。
 */
var app = getApp();
var ui = require('../../../utils/ui');
var offlineSync = require('../../../utils/offline-sync');
var skinBehavior = require('../../../utils/skin-behavior');
var qrQuery = require('../../../utils/qr-query');
var fmt = require('../../../utils/format');

function resolveMaxStock(stockQty) {
  if (stockQty === null || stockQty === undefined || stockQty === '') return 99;
  var n = Number(stockQty);
  if (!isFinite(n)) return 99;
  if (n <= 0) return 0;
  // 购物车以 0.01 为最小单位，不能因四舍五入而卖超实际余量。
  var cents = Math.round(n * 100);
  return cents / 100 <= n ? cents / 100 : (cents - 1) / 100;
}

Page({
  behaviors: [skinBehavior],

  stopMaskTap: function () {},

  data: {
    skin: 'noon',
    loading: true,
    loadError: false,
    errorMsg: '',
    stallName: '',
    stallCode: '',
    menuItems: [],
    categories: ['全部'],
    activeCategory: '全部',
    cart: [],            // [{product_id, sku_id, name, unit, price, quantity}]
    cartCount: 0,
    totalAmount: 0,
    totalText: '0.00',
    note: '',
    submitting: false,
    showNote: false,
    cartQtyMap: {},
    showCartPopup: false
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function (options) {
    var code = (options && options.code) || '';
    if (!code && options && options.q) {
      // 扫普通链接二维码：q 是整条 URL 的编码串，须先解码再取 ? 后子串解析
      // （两页共用 utils/qr-query，同 pages/trace/trace.js 口径）
      code = qrQuery.parseScanQuery(options.q).code || '';
    }
    if (!code) {
      this.setData({ loading: false, loadError: true, errorMsg: '点单码缺失，请重新扫描摊位二维码' });
      return;
    }
    this.setData({ stallCode: code });
    this.loadMenu();
  },

  // BUG-013：顾客免登录扫码分包是独立品牌浅色体系，不跟随摊主 App 的深色
  // 主题（顾客用的是自己的微信）。app.applyChromeTheme 全局设置原生导航栏/
  // tabBar，深色下会把 chrome 转暗造成「暗 chrome + 亮内容」割裂。
  // 进入分包复位亮色、离开时恢复摊主主题，对称可逆，不改全局主题逻辑。
  onShow: function () {
    this.applySkin(app.resolveSkin());
    try { app.applyChromeTheme('light'); } catch (e) {}
  },

  onHide: function () {
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
  },

  loadMenu: function () {
    var self = this;
    var code = this.data.stallCode;
    if (!code) return;
    this.setData({ loading: true, loadError: false });
    app.request({
      url: '/customer/' + encodeURIComponent(code) + '/menu',
      method: 'GET',
      auth: false,
      silentError: true
    }).then(function (data) {
      // 金额统一两位小数文本（fmt.money 千分位+两位小数），WXML 直接用 *Text 渲染
      var items = ((data && data.items) || []).map(function (it) {
        var maxStock = resolveMaxStock(it.stock_qty);
        return Object.assign({}, it, {
          maxStock: maxStock,
          soldOut: maxStock <= 0,
          priceText: fmt.money(it.price),
          originalText: it.original_price != null ? fmt.money(it.original_price) : ''
        });
      });
      var cats = ['全部'];
      ((data && data.categories) || []).forEach(function (c) {
        if (c && cats.indexOf(c) < 0) cats.push(c);
      });
      self.setData({
        loading: false,
        loadError: false,
        stallName: (data && data.stall_name) || '自助点单',
        menuItems: items,
        categories: cats,
        activeCategory: '全部'
      });
      if (self.data.cart && self.data.cart.length > 0) {
        var itemMap = {};
        items.forEach(function (it) { itemMap[String(it.product_id)] = it; });
        var reconciled = [];
        self.data.cart.forEach(function (c) {
          var latest = itemMap[String(c.product_id)];
          if (!latest || latest.soldOut) return;
          var q = Math.round(Math.min(Number(c.quantity), latest.maxStock) * 100) / 100;
          if (!isFinite(q) || q <= 0) return;
          reconciled.push(Object.assign({}, c, {
            price: latest.price,
            priceText: latest.priceText,
            quantity: q,
            stockQty: latest.maxStock
          }));
        });
        self._applyCart(reconciled);
      }
    }).catch(function (err) {
      var detail = (err && err.body && (err.body.detail || err.body.message)) || '';
      self.setData({
        loading: false,
        loadError: true,
        errorMsg: detail || '菜单加载失败，请稍后重试'
      });
    });
  },

  setCategory: function (e) {
    var cat = e.currentTarget.dataset.cat;
    if (!cat || cat === this.data.activeCategory) return;
    this.setData({ activeCategory: cat });
  },

  /** 按商品 id 从全表定位菜单行 —— 加购不能用渲染下标：品类筛选的 wx:if
   *  只是隐藏行，WXML 的 index 是全表下标，与过滤后数组必然错位。 */
  _findMenuItem: function (productId) {
    var items = this.data.menuItems;
    for (var i = 0; i < items.length; i++) {
      if (String(items[i].product_id) === String(productId)) return items[i];
    }
    return null;
  },

  addToCart: function (e) {
    if (this.data.submitting) return;
    var item = this._findMenuItem(e.currentTarget.dataset.id);
    if (!item) return;
    var maxStock = resolveMaxStock(item.stock_qty);
    if (maxStock <= 0) {
      wx.showToast({ title: '该商品已售罄', icon: 'none' });
      return;
    }
    var cart = this.data.cart.slice();
    var found = -1;
    for (var i = 0; i < cart.length; i++) {
      if (String(cart[i].product_id) === String(item.product_id)) { found = i; break; }
    }
    if (found < 0) {
      var initQty = Math.round(Math.min(1, maxStock) * 100) / 100;
      if (initQty <= 0) {
        wx.showToast({ title: '该商品已售罄', icon: 'none' });
        return;
      }
      cart.push({
        product_id: item.product_id,
        sku_id: item.sku_id,
        name: item.name,
        unit: item.unit,
        price: item.price,
        priceText: fmt.money(item.price),
        quantity: initQty,
        stockQty: maxStock
      });
    } else {
      var next = Math.round(Math.min(Number(cart[found].quantity) + 1, maxStock) * 100) / 100;
      if (next <= Number(cart[found].quantity)) {
        wx.showToast({ title: '已达今日可售余量', icon: 'none' });
        return;
      }
      cart[found].quantity = next;
      cart[found].stockQty = maxStock;
    }
    this._applyCart(cart);
  },

  changeQty: function (e) {
    if (this.data.submitting) return;
    var index = Number(e.currentTarget.dataset.index);
    var delta = Number(e.currentTarget.dataset.delta);
    var cart = this.data.cart.slice();
    if (!cart[index]) return;
    var maxStock = resolveMaxStock(cart[index].stockQty);
    if (maxStock <= 0) {
      cart.splice(index, 1);
      wx.showToast({ title: '该商品已售罄', icon: 'none' });
      this._applyCart(cart);
      return;
    }
    var next = Math.round((Number(cart[index].quantity) + delta) * 100) / 100;
    if (next <= 0) {
      cart.splice(index, 1);
    } else {
      if (delta > 0 && next > maxStock) {
        wx.showToast({ title: '已达今日可售余量', icon: 'none' });
        return;
      }
      cart[index].quantity = Math.min(next, maxStock);
    }
    this._applyCart(cart);
  },

  /** 手输精确数量（称重类商品支持小数，两位封顶） */
  editQty: function (e) {
    if (this.data.submitting) return;
    var self = this;
    var index = Number(e.currentTarget.dataset.index);
    var row = this.data.cart[index];
    if (!row) return;
    ui.prompt({
      title: '输入数量（' + row.unit + '）',
      placeholder: '当前 ' + row.quantity,
      value: '',
      inputType: 'digit',
    }).then(function (raw) {
      if (raw === null || self.data.submitting || self.data.cart[index] !== row) return;
      var qty = Math.round(Number(raw) * 100) / 100;
      if (!isFinite(qty) || qty <= 0) {
        wx.showToast({ title: '数量至少为 0.01', icon: 'none' });
        return;
      }
      var maxStock = resolveMaxStock(row.stockQty);
      var cart = self.data.cart.slice();
      if (maxStock <= 0) {
        cart.splice(index, 1);
        wx.showToast({ title: '该商品已售罄', icon: 'none' });
        self._applyCart(cart);
        return;
      }
      if (qty > maxStock) {
        qty = maxStock;
        wx.showToast({ title: '已按余量 ' + qty + ' 计', icon: 'none' });
      }
      cart[index].quantity = qty;
      cart[index].stockQty = maxStock;
      self._applyCart(cart);
    });
  },

  clearCart: function () {
    if (this.data.submitting) return;
    this._applyCart([]);
  },

  _applyCart: function (cart) {
    var total = 0;
    var count = 0;
    var qtyMap = {};
    cart.forEach(function (c) {
      total += Number(c.price) * Number(c.quantity);
      count += 1;
      qtyMap[c.product_id] = Number(c.quantity);
    });
    this.setData({
      cart: cart,
      cartCount: count,
      cartQtyMap: qtyMap,
      totalAmount: Math.round((total + Number.EPSILON) * 100) / 100,
      totalText: (Math.round((total + Number.EPSILON) * 100) / 100).toFixed(2),
      showCartPopup: count > 0 ? this.data.showCartPopup : false
    });
  },

  toggleCartPopup: function () {
    if (!this.data.cartCount) return;
    this.setData({ showCartPopup: !this.data.showCartPopup });
  },

  closeCartPopup: function () {
    this.setData({ showCartPopup: false });
  },

  onStepperChange: function (e) {
    if (this.data.submitting) return;
    var id = e.currentTarget.dataset.id;
    var val = Number(e.detail.value);
    var item = this._findMenuItem(id);
    if (!item) return;
    var max = resolveMaxStock(item.stock_qty);
    var cart = this.data.cart.slice();
    var found = -1;
    for (var i = 0; i < cart.length; i++) {
      if (String(cart[i].product_id) === String(id)) { found = i; break; }
    }
    if (!isFinite(val) || val <= 0) {
      if (found >= 0) cart.splice(found, 1);
    } else if (max <= 0) {
      if (found >= 0) cart.splice(found, 1);
      wx.showToast({ title: '该商品已售罄', icon: 'none' });
    } else {
      var q = Math.round(Math.min(val, max) * 100) / 100;
      if (q <= 0) {
        wx.showToast({ title: '数量至少为 0.01', icon: 'none' });
        return;
      } else if (found >= 0) {
        cart[found].quantity = q;
        cart[found].stockQty = max;
      } else {
        cart.push({
          product_id: item.product_id,
          sku_id: item.sku_id,
          name: item.name,
          unit: item.unit,
          price: item.price,
          priceText: fmt.money(item.price),
          quantity: q,
          stockQty: max
        });
      }
    }
    this._applyCart(cart);
  },

  toggleNote: function () {
    this.setData({ showNote: !this.data.showNote });
  },

  onNoteInput: function (e) {
    if (this.data.submitting) return;
    this.setData({ note: e.detail.value });
  },

  submitOrder: function () {
    var self = this;
    if (!this.data.cart.length || this.data.submitting) return;
    for (var i = 0; i < this.data.cart.length; i++) {
      var c = this.data.cart[i];
      var menuItem = this._findMenuItem(c.product_id);
      var maxStock = resolveMaxStock(menuItem ? menuItem.stock_qty : c.stockQty);
      var qty = Number(c.quantity);
      if (!isFinite(qty) || qty <= 0 || Math.round(qty * 100) / 100 !== qty) {
        wx.showToast({ title: '请检查商品数量，最小单位为 0.01', icon: 'none' });
        return;
      }
      if (maxStock <= 0) {
        wx.showToast({ title: '【' + c.name + '】已售罄，请移除后再提交', icon: 'none' });
        return;
      }
      if (Number(c.quantity) > maxStock) {
        wx.showToast({ title: '【' + c.name + '】超出今日可售余量', icon: 'none' });
        return;
      }
    }
    var code = this.data.stallCode;
    var payload = {
      items: this.data.cart.map(function (c) {
        return { product_id: c.product_id, sku_id: c.sku_id || null, quantity: c.quantity };
      })
    };
    var note = String(this.data.note || '').trim();
    if (note) payload.note = note.slice(0, 100);
    // 响应丢失时，重试相同订单必须重用请求号，否则后端会生成另一笔订单。
    var signature = JSON.stringify([code, payload.items, payload.note || '']);
    if (!this._orderAttempt || this._orderAttempt.signature !== signature) {
      this._orderAttempt = {
        signature: signature,
        id: 'c' + offlineSync.uuidv4().replace(/-/g, '').slice(0, 24)
      };
    }
    payload.client_request_id = this._orderAttempt.id;
    this.setData({ submitting: true });
    app.request({
      url: '/customer/' + encodeURIComponent(code) + '/orders',
      method: 'POST',
      data: payload,
      auth: false,
      retrySafe: true,
      idempotencyKey: payload.client_request_id,
      silentError: true
    }).then(function (data) {
      self.setData({ submitting: false });
      // 幂等重放与首单同处理：带订单号去结果页轮询
      wx.redirectTo({
        url: '/pkg-customer/pages/order-status/order-status?code=' + encodeURIComponent(code)
          + '&order_id=' + encodeURIComponent(data.order_id)
          + '&total=' + encodeURIComponent(String(data.total_amount))
      });
    }).catch(function (err) {
      self.setData({ submitting: false });
      var body = (err && err.body) || {};
      var msg = body.detail || body.message || '';
      if (err && err.statusCode === 409) {
        // 售罄/库存不足：刷新菜单拿到最新余量后提示
        msg = msg || '所选商品已售罄';
        ui.alert({
          title: '库存有变化',
          content: msg,
          confirmText: '知道了',
        }).then(function () { self.loadMenu(); });
        return;
      }
      if (err && err.statusCode === 404) {
        ui.alert({
          title: '点单码已失效',
          content: msg || '请联系摊主获取最新二维码'
        });
        return;
      }
      wx.showToast({ title: String(msg || '提交失败，请重试'), icon: 'none' });
    });
  }
});
