/**
 * N9-F3 商品进销存流水报表
 * 数据：GET /api/v1/reports/stock-flow（纯读聚合，服务端保证四流恒等式）
 * 主题：沿用 skinBehavior（与 pkg-insight 其它页面一致）
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var ui = require('../../utils/ui');

function cstDay(offsetDays) {
  var d = new Date(Date.now() + 8 * 3600 * 1000 + offsetDays * 86400000);
  return d.toISOString().slice(0, 10);
}

function round2(n) { return Math.round((Number(n) || 0) * 100) / 100; }

Page({
  behaviors: [skinBehavior],
  data: {
    skinClass: '',
    startDate: '', endDate: '', quickRange: '7d',
    items: [], total: 0, page: 1, limit: 20, hasMore: false,
    loading: false, loadError: false, errorMsg: '', summary: null,
    permissionDenied: false
  },

  onUnload: function () {
    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）
    // A1-07：清理下拉刷新兜底定时器
    if (this._pullFallbackTimer) { clearTimeout(this._pullFallbackTimer); this._pullFallbackTimer = null; }
    require('../../utils/page-cleanup').cleanup(this);
  },

  onLoad: function () {
    if (!PermissionGate.guard('view_profit')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    this.applySkinClass(app.resolveSkin());
    this._flowSeq = 0; // A1-07：请求序号，新请求覆盖在途旧响应
    this.setData({ startDate: cstDay(-6), endDate: cstDay(0) });
    this.loadFlow(true);
  },

  onShow: function () {
    if (!PermissionGate.guard('view_profit')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    this.applySkinClass(app.resolveSkin());
  },

  onPullDownRefresh: function () {
    var self = this;
    var stopped = false;
    var finish = function () {
      if (stopped) return;
      stopped = true;
      if (self._pullFallbackTimer) { clearTimeout(self._pullFallbackTimer); self._pullFallbackTimer = null; }
      wx.stopPullDownRefresh();
    };
    // A1-07：无条件兜底——即使 loadFlow 内部异常或响应被覆盖未回调，也保证动画收起
    if (this._pullFallbackTimer) clearTimeout(this._pullFallbackTimer);
    this._pullFallbackTimer = setTimeout(finish, 5000);
    this.loadFlow(true, finish);
  },

  onStartDate: function () {
    var self = this;
    return ui.pickDate({ title: '起始日期', value: this.data.startDate, quick: false }).then(function (v) {
      if (!v) return null;
      self.setData({ startDate: v, quickRange: '' });
      self.loadFlow(true);
      return null;
    });
  },

  onEndDate: function () {
    var self = this;
    return ui.pickDate({ title: '结束日期', value: this.data.endDate, quick: false }).then(function (v) {
      if (!v) return null;
      self.setData({ endDate: v, quickRange: '' });
      self.loadFlow(true);
      return null;
    });
  },

  setQuickRange: function (e) {
    var range = (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.range) || '7d';
    var haptic = require('../../utils/haptic');
    if (haptic && haptic.selection) haptic.selection();
    var start = cstDay(-6);
    var end = cstDay(0);
    if (range === 'today') {
      start = cstDay(0);
    } else if (range === '30d') {
      start = cstDay(-29);
    } else {
      range = '7d';
      start = cstDay(-6);
    }
    this.setData({ startDate: start, endDate: end, quickRange: range });
    this.loadFlow(true);
  },

  retry: function () { this.loadFlow(true); },

  loadMore: function () {
    if (!this.data.hasMore || this.data.loading) return;
    this.loadFlow(false);
  },

  loadFlow: function (reset, done) {
    var self = this;
    if (this.data.startDate && this.data.endDate && this.data.startDate > this.data.endDate) {
      wx.showToast({ title: '起始日期不能晚于结束日期', icon: 'none' });
      this.setData({
        loading: false,
        loadError: true,
        errorMsg: '起始日期不能晚于结束日期，请重新选择'
      });
      if (typeof done === 'function') done();
      return;
    }
    // A1-07：每次调用推进序号，使所有在途旧响应失效（新请求覆盖旧响应语义）；
    // 日期切换 / 下拉刷新不再被 loading 守卫静默吞掉。
    var seq = ++this._flowSeq;
    if (this.data.loading) {
      // loading 分支必须执行 done（收起下拉刷新动画）；
      // 本请求仍继续发出，旧响应因序号不匹配而丢弃。
      if (typeof done === 'function') done();
      done = null; // 标记本次回调已消费，避免请求结束时重复执行
    }
    var page = reset ? 1 : this.data.page + 1;
    this.setData({ loading: true, loadError: false });
    app.request({
      url: '/reports/stock-flow',
      data: {
        start: this.data.startDate, end: this.data.endDate,
        page: page, limit: this.data.limit
      }
    }).then(function (res) {
      if (seq !== self._flowSeq) { // 已被更新的请求覆盖，丢弃旧响应，不写数据
        if (typeof done === 'function') done();
        return;
      }
      var d = (res && res.data) ? res.data : (res || {});
      var list = d.items || [];
      var items = reset ? list : self.data.items.concat(list);
      var total = Number(d.total || 0);
      // A3-05：汇总纳入 other_adjust_qty；用后端 balance_check / 带符号字段做恒等式校验。
      // 明细行字段不变（sale_out_qty / waste_out_qty 仍是 abs 正数，仅展示用）。
      var sum = { opening: 0, purchase: 0, sale: 0, waste: 0, other: 0, closing: 0 };
      var balanceDiff = 0;          // 逐行 balance_check 求和（后端已按带符号四流算好）
      var signedSaleSum = 0, signedWasteSum = 0; // 带符号字段本地复算交叉验证
      items.forEach(function (r) {
        sum.opening += Number(r.opening_qty) || 0;
        sum.purchase += Number(r.purchase_qty) || 0;
        sum.sale += Number(r.sale_out_qty) || 0;
        sum.waste += Number(r.waste_out_qty) || 0;
        sum.other += Number(r.other_adjust_qty) || 0;
        sum.closing += Number(r.closing_qty) || 0;
        balanceDiff += Number(r.balance_check) || 0;
        var ss = r.signed_sale_qty !== undefined ? Number(r.signed_sale_qty) : -(Number(r.sale_out_qty) || 0);
        var sw = r.signed_waste_qty !== undefined ? Number(r.signed_waste_qty) : -(Number(r.waste_out_qty) || 0);
        signedSaleSum += ss;
        signedWasteSum += sw;
      });
      Object.keys(sum).forEach(function (k) { sum[k] = round2(sum[k]); });
      // 本地复算：期初 + 进货 + 销售(带符号) + 损耗(带符号) + 其它 - 期末，应 ≈ 0
      var localDiff = round2(sum.opening + sum.purchase + signedSaleSum + signedWasteSum + sum.other - sum.closing);
      // 以后端 balance_check 为准，本地复算兜底（兼容后端未下发 balance_check 的旧响应）
      var effectiveDiff = items.length && items[0].balance_check !== undefined ? round2(balanceDiff) : localDiff;
      sum.otherLabel = (Number(sum.other) >= 0 ? '+' : '') + sum.other;
      sum.balanceOk = Math.abs(effectiveDiff) < 0.01;
      sum.balanceLabel = sum.balanceOk ? '恒等式校验：平衡' : ('恒等式校验：偏差 ' + effectiveDiff);
      sum.balanceClass = sum.balanceOk ? 'ok' : 'warn';
      sum.equation = (d && d.equation) || '期初 + 进货 + 销售(带符号) + 损耗(带符号) + 其它调整 = 期末';
      self.setData({
        items: items, total: total, page: page, summary: sum,
        hasMore: items.length < total, loading: false, loadError: false
      });
      if (typeof done === 'function') done();
    }).catch(function (err) {
      if (seq !== self._flowSeq) {
        if (typeof done === 'function') done();
        return;
      }
      self.setData({
        loading: false, loadError: true,
        errorMsg: (err && err.body && err.body.detail) ||
          '进销存报表没加载出来，请检查网络后下拉重试'
      });
      if (typeof done === 'function') done();
    });
  }
});
