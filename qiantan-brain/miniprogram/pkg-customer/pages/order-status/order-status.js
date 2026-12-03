/**
 * 顾客点单结果页 — 提交成功后轮询订单状态（免登录，商户 + 订单号限定）。
 *
 * 状态机（后端 _customer_order_data）：
 *   pending_confirm（待摊主确认）→ pending（摊主已接单，请到摊前付款）
 *   → paid/credit（已完成）；cancelled（摊主未接单）。
 */
var app = getApp();
var haptic = require('../../../utils/haptic');
var skinBehavior = require('../../../utils/skin-behavior');
var fmt = require('../../../utils/format');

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

function calcStep(status) {
  if (status === 'pending_confirm') return 0;
  if (status === 'pending' || status === 'held' || status === 'cancelled') return 1;
  if (status === 'paid' || status === 'credit' || status === 'partial' || status === 'refunded' || status === 'partial_refund') return 2;
  return 0;
}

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
    stepCurrent: 0,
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
    var self = this;
    this._netListener = function (res) {
      if (res && res.isConnected === false) {
        if (self._pollTimer) {
          clearTimeout(self._pollTimer);
          self._pollTimer = null;
        }
        self.setData({ polling: false });
      } else if (res && res.isConnected === true) {
        var curStatus = self.data.order && self.data.order.status;
        if (!self._pollStopped && !self.data.loading && !self.data.pollExpired && curStatus && !TERMINAL[curStatus]) {
          self._pollLeft = POLL_MAX_TIMES;
          self._startPolling();
        }
      }
    };
    if (typeof wx !== 'undefined' && wx.onNetworkStatusChange) {
      wx.onNetworkStatusChange(this._netListener);
    }
    this.loadStatus();
  },

  onUnload: function () {
    this._stopPolling();
    // BUG-013：离开顾客分包恢复摊主主题
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
    require('../../../utils/page-cleanup').cleanup(this);
  },

  onHide: function () {
    this._stopPolling();
    try { app.applyChromeTheme(app.globalData.theme || 'light'); } catch (e) {}
  },

  onShow: function () {
    this.applySkin(app.resolveSkin());
    // BUG-013：顾客端恒亮色，复位系统 chrome 避免「暗 chrome + 亮内容」
    try { app.applyChromeTheme('light'); } catch (e) {}
    var s = this.data.order && this.data.order.status;
    // A1-01：重启前先复位停止标志，由 _startPolling 用新请求序号覆盖所有在途旧链，
    // 保证重进页面后始终只有一条轮询链。
    if (!this._pollTimer && !this.data.loading && !this.data.pollExpired && s && !TERMINAL[s]) {
      this._pollStopped = false;
      this._startPolling();
    }
  },

  _clearPollingTimer: function () {
    if (this._pollTimer) {
      clearTimeout(this._pollTimer);
      this._pollTimer = null;
    }
  },

  _stopPolling: function () {
    // A1-01：置停止标志 + 推进请求序号 + 清句柄。
    // 推进序号使「请求在途」（此时 _pollTimer 已被 tick 置 null，无句柄可清）
    // 的那次回调返回后因序号不匹配而放弃 setData 与排下一次 setTimeout。
    this._pollStopped = true;
    this._pollSeq = (this._pollSeq || 0) + 1;
    this._clearPollingTimer();
  },

  /** 金额统一两位小数文本（fmt.money 千分位+两位小数）——付款金额是最该严谨的门面 */
  _decorateOrder: function (data) {
    var order = data || {};
    order.totalAmountText = fmt.money(order.total_amount);
    (order.items || []).forEach(function (it) {
      it.amountText = it.total_amount != null ? fmt.money(it.total_amount) : '';
    });
    return order;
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
        order: self._decorateOrder(data),
        statusIcon: icon,
        statusClass: cls,
        stepCurrent: calcStep(status)
      });
      if (stillWaiting) {
        self._startPolling();
      } else {
        self._stopPolling();
      }
    }).catch(function (err) {
      var body = (err && err.body) || {};
      var statusCode = (err && (err.statusCode || err.status || (err.response && err.response.status))) || 0;
      if (statusCode === 404 || body.detail === 'Order not found' || body.detail === '订单不存在') {
        self._clearPollingTimer();
        self._stopPolling();
      }
      self.setData({
        loading: false,
        loadError: true,
        errorMsg: body.detail || body.message || '订单查询失败，请稍后重试'
      });
    });
  },

  _startPolling: function () {
    var self = this;
    // A1-01：每条轮询链分配唯一序号；复位停止标志。旧链在途请求的回调
    // 因 _pollStopped / 序号不匹配被丢弃，不再排程，全场只保留这一条链。
    this._pollStopped = false;
    this._pollSeq = (this._pollSeq || 0) + 1;
    var seq = this._pollSeq;
    if (this._pollTimer) { clearTimeout(this._pollTimer); this._pollTimer = null; }
    var tick = function () {
      self._pollTimer = null;
      // 链已被停止 / 已被新链取代：既不发请求也不排下一次
      if (self._pollStopped || seq !== self._pollSeq) return;
      // BUG-027：不再直接改 this.data，改用实例字段（状态变更一律走 setData）
      if (self._pollLeft === undefined) self._pollLeft = POLL_MAX_TIMES;
      self._pollLeft -= 1;
      if (self._pollLeft <= 0) {
        self._stopPolling();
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
        // A1-01：请求返回后先判断页面/链是否仍存活，再决定是否渲染与排程
        if (self._pollStopped || seq !== self._pollSeq) return;
        self._pollErrCount = 0; // 成功响应，复位错误计数
        var prevStatus = self.data.order && self.data.order.status;
        var nextStatus = data && data.status;
        if (prevStatus === 'pending_confirm' && (nextStatus === 'pending' || nextStatus === 'paid')) {
          haptic.success();
        }
        if (data && data.status && TERMINAL[data.status]) {
          var icon = STATUS_ICON[data.status] || '…';
          var cls = STATUS_CLASS[data.status] || 'pending';
          self.setData({
            order: self._decorateOrder(data),
            statusIcon: icon,
            statusClass: cls,
            stepCurrent: calcStep(data.status),
            polling: false
          });
          self._stopPolling();
          return;
        }
        if (data && data.status) {
          var icon2 = STATUS_ICON[data.status] || '…';
          var cls2 = STATUS_CLASS[data.status] || 'pending';
          self.setData({
            order: self._decorateOrder(data),
            statusIcon: icon2,
            statusClass: cls2,
            stepCurrent: calcStep(data.status),
            polling: true
          });
        } else {
          self.setData({ polling: true });
        }
        self._pollTimer = setTimeout(tick, POLL_INTERVAL_MS);
      }).catch(function (err) {
        if (self._pollStopped || seq !== self._pollSeq) return;
        var statusCode = (err && (err.statusCode || err.status || (err.response && err.response.status))) || 0;
        var body = (err && err.body) || {};
        // 终态错误拦截：404 订单不存在或已被取消，直接终止轮询并提示
        if (statusCode === 404 || body.detail === 'Order not found' || body.detail === '订单不存在') {
          self._clearPollingTimer();
          self._stopPolling();
          self.setData({
            polling: false,
            loadError: true,
            errorMsg: '订单不存在或已被取消'
          });
          return;
        }
        // 其它偶发网络/服务异常：执行退避重试（连续失败3次后退避至15秒）
        self._pollErrCount = (self._pollErrCount || 0) + 1;
        var delay = Math.min(15000, POLL_INTERVAL_MS * (self._pollErrCount >= 3 ? 3 : 1));
        self.setData({ polling: true });
        self._pollTimer = setTimeout(tick, delay);
      });
    };
    this.setData({ polling: true });
    this._pollTimer = setTimeout(tick, POLL_INTERVAL_MS);
  },

  refreshNow: function () {
    this._stopPolling();
    this._pollLeft = POLL_MAX_TIMES;
    this._pollErrCount = 0;
    this.setData({ loading: true, pollExpired: false });
    this.loadStatus();
  },

  backToMenu: function () {
    wx.redirectTo({
      url: '/pkg-customer/pages/menu/menu?code=' + encodeURIComponent(this.data.stallCode)
    });
  },

  copyOrderNo: function () {
    var order = this.data.order;
    var no = order && (order.order_no || order.id);
    if (!no) {
      wx.showToast({ title: '暂无单号', icon: 'none' });
      return;
    }
    haptic.light();
    wx.setClipboardData({
      data: String(no),
      success: function () {
        wx.showToast({ title: '单号已复制，可出示给摊主', icon: 'none' });
      }
    });
  }
});
