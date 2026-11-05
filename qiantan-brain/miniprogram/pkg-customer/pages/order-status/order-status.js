/**
 * 顾客点单结果页 — 提交成功后轮询订单状态（免登录，商户 + 订单号限定）。
 *
 * 状态机（后端 _customer_order_data）：
 *   pending_confirm（待摊主确认）→ pending（摊主已接单，请到摊前付款）
 *   → paid/credit（已完成）；cancelled（摊主未接单）。
 */
var app = getApp();
var skinBehavior = require('../../../utils/skin-behavior');

var POLL_INTERVAL_MS = 5000;
// BUG-030：由 5 分钟延长到 30 分钟，摊主较晚接单/收款时不至于静默停轮询；
// 到上限后页面显示「刷新状态」入口（pollExpired），不是无声无息。
var POLL_MAX_TIMES = 360;
// 终态集合：命中即停止轮询并渲染终态；pending_confirm/pending 及未知态继续轮询，
// 使摊主接单(pending)与收款(paid/credit)后状态能回流到顾客端。
var TERMINAL = { paid: 1, credit: 1, cancelled: 1, refunded: 1, partial_refund: 1 };
// BUG-029：状态 → 图标/样式映射补齐 held/partial/refunded/partial_refund，
// 与后端 status_label 全集对齐，避免落到 '…' + pending 兜底样式。
var STATUS_ICON = {
  pending_confirm: '⏳', pending: '🧺', held: '⏸', partial: '◐',
  paid: '✓', credit: '✓', refunded: '↩', partial_refund: '↩', cancelled: '✕'
};
var STATUS_CLASS = {
  pending_confirm: 'pending', pending: 'accepted', held: 'pending', partial: 'accepted',
  paid: 'done', credit: 'done', refunded: 'rejected', partial_refund: 'rejected', cancelled: 'rejected'
};

Page({
  behaviors: [skinBehavior],

  data: {
    skin: 'noon',
    stallCode: '',
    orderId: '',
    loading: true,
    loadError: false,
    errorMsg: '',
    order: null,
    statusIcon: '⏳',
    statusClass: 'pending',
    polling: false,
    pollTimer: null,
    pollExpired: false
  },

  onLoad: function (options) {
    var code = (options && options.code) || '';
    var orderId = (options && options.order_id) || '';
    if (!code || !orderId) {
      this.setData({ loading: false, loadError: true, errorMsg: '缺少订单信息，请从摊位点单页进入' });
      return;
    }
    this.setData({ stallCode: code, orderId: orderId });
    this.loadStatus();
  },

  onUnload: function () {
    this._stopPolling();
    // BUG-013：离开顾客分包恢复摊主主题
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
  },

  onHide: function () {
    this._stopPolling();
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
  },

  onShow: function () {
    // BUG-013：顾客端恒亮色，复位系统 chrome 避免「暗 chrome + 亮内容」
    try { app.applyChromeTheme('light'); } catch (e) {}
    var s = this.data.order && this.data.order.status;
    if (!this._pollTimer && !this.data.loading && s && !TERMINAL[s]) {
      this._startPolling();
    }
  },

  _stopPolling: function () {
    if (this._pollTimer) {
      clearTimeout(this._pollTimer);
      this._pollTimer = null;
    }
  },

  loadStatus: function () {
    var self = this;
    var code = this.data.stallCode;
    var orderId = this.data.orderId;
    if (!code || !orderId) return;
    app.request({
      url: '/customer/' + encodeURIComponent(code) + '/orders/' + encodeURIComponent(orderId),
      method: 'GET',
      auth: false,
      silentError: true
    }).then(function (data) {
      var status = (data && data.status) || '';
      var icon = STATUS_ICON[status] || '…';
      var cls = STATUS_CLASS[status] || 'pending';
      var stillWaiting = !TERMINAL[status];
      self.setData({
        loading: false,
        loadError: false,
        order: data,
        statusIcon: icon,
        statusClass: cls
      });
      if (stillWaiting) {
        self._startPolling();
      } else {
        self._stopPolling();
      }
    }).catch(function (err) {
      var body = (err && err.body) || {};
      self.setData({
        loading: false,
        loadError: true,
        errorMsg: body.detail || body.message || '订单查询失败，请稍后重试'
      });
    });
  },

  _startPolling: function () {
    var self = this;
    if (this._pollTimer) return;
    var tick = function () {
      self._pollTimer = null;
      // BUG-027：不再直接改 this.data，改用实例字段（状态变更一律走 setData）
      if (self._pollLeft === undefined) self._pollLeft = POLL_MAX_TIMES;
      self._pollLeft -= 1;
      if (self._pollLeft <= 0) {
        self.setData({ polling: false, pollExpired: true });
        return;
      }
      app.request({
        url: '/customer/' + encodeURIComponent(self.data.stallCode)
          + '/orders/' + encodeURIComponent(self.data.orderId),
        method: 'GET',
        auth: false,
        silentError: true
      }).then(function (data) {
        if (data && data.status && TERMINAL[data.status]) {
          var icon = STATUS_ICON[data.status] || '…';
          var cls = STATUS_CLASS[data.status] || 'pending';
          self.setData({ order: data, statusIcon: icon, statusClass: cls, polling: false });
          return;
        }
        self.setData({ polling: true });
        self._pollTimer = setTimeout(tick, POLL_INTERVAL_MS);
      }).catch(function () {
        // 轮询中偶发网络错误不终止，继续等下一轮
        self.setData({ polling: true });
        self._pollTimer = setTimeout(tick, POLL_INTERVAL_MS);
      });
    };
    this.setData({ polling: true });
    this._pollTimer = setTimeout(tick, POLL_INTERVAL_MS);
  },

  refreshNow: function () {
    this._stopPolling();
    this._pollLeft = POLL_MAX_TIMES;
    this.setData({ loading: true, pollExpired: false });
    this.loadStatus();
  },

  backToMenu: function () {
    wx.redirectTo({
      url: '/pkg-customer/pages/menu/menu?code=' + encodeURIComponent(this.data.stallCode)
    });
  }
});
