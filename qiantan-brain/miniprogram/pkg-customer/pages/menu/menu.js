/**
 * 顾客扫码自助点单 — 菜单页（免登录）
 *
 * 入口：摊位点单二维码（普通链接二维码 → 本页），支持 options.q 解析
 * （与 pages/trace/trace.js 同款合规路径）与直达参数 code。
 * 流程：浏览当日在售菜单 → 选品提量 → 提交『待确认订单』（不付款，
 * 摊主确认后到摊前当面收款）→ 跳转下单结果页轮询状态。
 */
var app = getApp();
var offlineSync = require('../../../utils/offline-sync');
var skinBehavior = require('../../../utils/skin-behavior');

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
    showNote: false
  },

  onLoad: function (options) {
    var code = (options && options.code) || '';
    if (!code && options && options.q) {
      var params = this._parseQuery(decodeURIComponent(options.q));
      code = params.code || '';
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
    try { app.applyChromeTheme('light'); } catch (e) {}
  },

  onHide: function () {
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
  },

  _parseQuery: function (qs) {
    var result = {};
    if (!qs) return result;
    var pairs = qs.split('&');
    for (var i = 0; i < pairs.length; i++) {
      var parts = pairs[i].split('=');
      if (parts.length === 2) result[decodeURIComponent(parts[0])] = decodeURIComponent(parts[1]);
    }
    return result;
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
      var items = (data && data.items) || [];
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

  /** 当前品类筛选下可见的菜单行 */
  _visibleItems: function () {
    var cat = this.data.activeCategory;
    if (!cat || cat === '全部') return this.data.menuItems;
    return this.data.menuItems.filter(function (it) { return it.group === cat; });
  },

  addToCart: function (e) {
    var index = Number(e.currentTarget.dataset.index);
    var visible = this._visibleItems();
    var item = visible[index];
    if (!item) return;
    var cart = this.data.cart.slice();
    var found = -1;
    for (var i = 0; i < cart.length; i++) {
      if (cart[i].product_id === item.product_id) { found = i; break; }
    }
    if (found < 0) {
      cart.push({
        product_id: item.product_id,
        sku_id: item.sku_id,
        name: item.name,
        unit: item.unit,
        price: item.price,
        quantity: 1,
        stockQty: item.stock_qty
      });
    } else {
      var next = Math.min(Number(cart[found].quantity) + 1, Number(item.stock_qty) || 99);
      if (next <= cart[found].quantity) {
        wx.showToast({ title: '已达今日可售余量', icon: 'none' });
        return;
      }
      cart[found].quantity = next;
    }
    this._applyCart(cart);
  },

  changeQty: function (e) {
    var index = Number(e.currentTarget.dataset.index);
    var delta = Number(e.currentTarget.dataset.delta);
    var cart = this.data.cart.slice();
    if (!cart[index]) return;
    var next = Number(cart[index].quantity) + delta;
    if (next <= 0) {
      cart.splice(index, 1);
    } else {
      if (next > Number(cart[index].stockQty || 99)) {
        wx.showToast({ title: '已达今日可售余量', icon: 'none' });
        return;
      }
      cart[index].quantity = next;
    }
    this._applyCart(cart);
  },

  /** 手输精确数量（称重类商品支持小数，两位封顶） */
  editQty: function (e) {
    var self = this;
    var index = Number(e.currentTarget.dataset.index);
    var row = this.data.cart[index];
    if (!row) return;
    wx.showModal({
      title: '输入数量（' + row.unit + '）',
      editable: true,
      placeholderText: '当前 ' + row.quantity,
      success: function (r) {
        if (!r.confirm) return;
        var qty = Number(r.content);
        if (!isFinite(qty) || qty <= 0) {
          wx.showToast({ title: '数量需大于0', icon: 'none' });
          return;
        }
        qty = Math.round(qty * 100) / 100;
        if (qty > Number(row.stockQty || 99)) {
          qty = Number(row.stockQty || 99);
          wx.showToast({ title: '已按余量 ' + qty + ' 计', icon: 'none' });
        }
        var cart = self.data.cart.slice();
        cart[index].quantity = qty;
        self._applyCart(cart);
      }
    });
  },

  clearCart: function () {
    this._applyCart([]);
  },

  _applyCart: function (cart) {
    var total = 0;
    var count = 0;
    cart.forEach(function (c) {
      total += Number(c.price) * Number(c.quantity);
      count += 1;
    });
    this.setData({
      cart: cart,
      cartCount: count,
      totalAmount: Math.round((total + Number.EPSILON) * 100) / 100,
      totalText: (Math.round((total + Number.EPSILON) * 100) / 100).toFixed(2)
    });
  },

  toggleNote: function () {
    this.setData({ showNote: !this.data.showNote });
  },

  onNoteInput: function (e) {
    this.setData({ note: e.detail.value });
  },

  submitOrder: function () {
    var self = this;
    if (!this.data.cart.length || this.data.submitting) return;
    var code = this.data.stallCode;
    var payload = {
      client_request_id: 'c' + offlineSync.uuidv4().replace(/-/g, '').slice(0, 24),
      items: this.data.cart.map(function (c) {
        return { product_id: c.product_id, sku_id: c.sku_id || null, quantity: c.quantity };
      })
    };
    var note = String(this.data.note || '').trim();
    if (note) payload.note = note.slice(0, 100);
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
        wx.showModal({
          title: '库存有变化',
          content: msg,
          showCancel: false,
          confirmText: '知道了',
          success: function () { self.loadMenu(); }
        });
        return;
      }
      if (err && err.statusCode === 404) {
        wx.showModal({
          title: '点单码已失效',
          content: msg || '请联系摊主获取最新二维码',
          showCancel: false
        });
        return;
      }
      wx.showToast({ title: String(msg || '提交失败，请重试'), icon: 'none' });
    });
  }
});
