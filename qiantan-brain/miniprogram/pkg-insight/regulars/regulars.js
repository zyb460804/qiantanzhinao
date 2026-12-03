/**
 * 熟客雷达 — 谁最照顾生意，一眼看清
 *
 * 数据来源:
 *   /ops/customers/regulars — 后端聚合现结+赊账订单（消费单数/累计/客单价/最近来访/欠款/流失预警）
 *
 * 设计: v5 鲜·晨光菜市；等级 vip(金)/regular(绿)/new(蓝)；
 *       流失预警（≥14天未来且有复购）用摊主人话提示走动建议。
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var TimeFormat = require('../../utils/time-format');

var LEVEL_STYLE = {
  vip: { label: '贵宾', cls: 'lv-vip' },
  regular: { label: '常客', cls: 'lv-regular' },
  new: { label: '新客', cls: 'lv-new' },
};

function fmtMoney(v) {
  var n = Number(v) || 0;
  return n.toFixed(2).replace(/\.00$/, '');
}

function fmtDaysAgo(iso) {
  if (!iso) return '还没来过';
  // 后端 naive-UTC ISO 串：统一走 time-format 按 UTC 解析真实时刻（斜杠+T 混合格式
  // 各引擎均解析为 Invalid Date，且按本地时区解释会与 days_since_last_visit 漂移 8 小时）
  var ts = TimeFormat.toTimestamp(iso);
  if (isNaN(ts)) return '—';
  var days = Math.floor((Date.now() - ts) / 86400000);
  if (days <= 0) return '今天来过';
  if (days === 1) return '昨天来过';
  if (days < 30) return days + '天未来';
  return Math.floor(days / 30) + '个月未来';
}

// 摊主式的「走动」建议：按未到访天数给不同温度的话术
function visitHint(days) {
  if (days === null || days === undefined) return '';
  if (days >= 45) return '个把月没照面了，捎点新到的货知会一声';
  if (days >= 30) return '一个月没来了，留一份他家常买的';
  if (days >= 14) return '半个月没来，带把小葱走走关系';
  return '';
}

Page({
  behaviors: [skinBehavior],

  data: {
    permissionDenied: false,
    loading: true,
    loadError: false,
    filter: 'all',            // all | vip | risk | debt
    regulars: [],             // 渲染用列表
    rawCount: 0,
    vipCount: 0,
    riskCount: 0,
    debtTotalText: '0',
    expanded: '',             // 展开详情的客户名
    // 熟客集点（轻营销闭环）：集点排行 + 集满待发放；未开启/加载失败整块隐藏
    loyaltyEnabled: false,
    loyaltyThreshold: 0,
    loyaltyRank: [],          // [{name, points, rankNo, ready}]（点数降序前 5）
    readyList: [],            // [{name, points, discountText}]（已集满待发放）
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () {
    if (!PermissionGate.guard('credit_sale')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    // 修复（MOD-54）：接皮肤行为——skinClass/uiDark/elderMode 此前恒 undefined，
    // wxss 的 .ui-dark 覆写是死代码，深色模式下本页保持亮色与同域页断崖
    this.applySkinClass(app.resolveSkin());
    this.reload();
  },

  onShow: function () {
    if (!PermissionGate.guard('credit_sale')) {
      this.setData({ permissionDenied: true, loading: false });
      return;
    }
    // 页面外（如设置页）可能切换过深色/长辈模式，回页时刷新
    this.applySkinClass(app.resolveSkin());
  },

  onPullDownRefresh: function () {
    if (!PermissionGate.guard('credit_sale')) {
      this.setData({ permissionDenied: true, loading: false });
      wx.stopPullDownRefresh();
      return;
    }
    this.reload(function () { wx.stopPullDownRefresh(); });
  },

  reload: function (done) {
    var self = this;
    this.setData({ loading: true, loadError: false });
    app.request({ url: '/ops/customers/regulars', data: { days: 90 } })
      .then(function (list) {
        self._raw = Array.isArray(list) ? list : [];
        self._allRaw = self._raw; // 全店口径快照（MOD-88）
        // 修复（MOD-104③）：后端按累计消费截取前 100，如实提示截断口径
        if (self._raw.length >= 100) {
          wx.showToast({ title: '按累计消费显示前 100 位客户', icon: 'none', duration: 2500 });
        }
        self._apply();
      })
      .catch(function () {
        self.setData({ loading: false, loadError: true });
      })
      .then(function () { if (done) done(); });
    this.loadLoyalty(); // 并行拉集点（失败静默，整块隐藏不阻塞雷达主列表）
  },

  // ==================== 熟客集点（轻营销闭环） ====================
  // 数据源 /loyalty（点数降序排行，附集满标记）；阈值来自 /loyalty/settings。
  loadLoyalty: function () {
    var self = this;
    var seq = (this._loyaltySeq = (this._loyaltySeq || 0) + 1);
    app.request({ url: '/loyalty/settings', silentError: true }).then(function (s) {
      if (seq !== self._loyaltySeq) return null;
      if (!s || !s.enabled) {
        self.setData({ loyaltyEnabled: false, loyaltyRank: [], readyList: [] });
        return null;
      }
      self.setData({ loyaltyEnabled: true, loyaltyThreshold: Number(s.threshold) || 0 });
      return app.request({ url: '/loyalty', data: { limit: 20 }, silentError: true }).then(function (rows) {
        if (seq !== self._loyaltySeq) return;
        var list = Array.isArray(rows) ? rows : [];
        var rank = list.slice(0, 5).map(function (r, idx) {
          return { name: r.customer_name, points: Number(r.points) || 0, rankNo: idx + 1, ready: !!r.ready };
        });
        var readyList = list.filter(function (r) { return r.ready; }).slice(0, 10).map(function (r) {
          return { name: r.customer_name, points: Number(r.points) || 0 };
        });
        self.setData({ loyaltyRank: rank, readyList: readyList });
      });
    }).catch(function () {
      // 集点是增值功能：失败静默，雷达主列表不受影响
    });
  },

  // 修复（MOD-88）：汇总统计恒基于全量客户（hero 是「全店汇总」语义），
  // 不再随筛选子集变化；当前列表按 this.data.filter 派生，下拉刷新同样保持当前筛选态
  _apply: function () {
    var all = this._allRaw || this._raw || [];
    var allVip = 0, allRisk = 0, allDebt = 0;
    all.forEach(function (e) {
      if (e.level === 'vip') allVip++;
      if (e.at_risk) allRisk++;
      if (e.credit_balance > 0) allDebt += Number(e.credit_balance) || 0;
    });
    var f = this.data.filter || 'all';
    var raw = all;
    if (f === 'vip') raw = all.filter(function (x) { return x.level === 'vip'; });
    else if (f === 'risk') raw = all.filter(function (x) { return x.at_risk; });
    else if (f === 'debt') raw = all.filter(function (x) { return (x.credit_balance || 0) > 0; });
    var items = raw.map(function (e) {
      var lv = LEVEL_STYLE[e.level] || LEVEL_STYLE.new;
      return {
        name: e.customer_name,
        level: e.level,
        levelLabel: lv.label,
        levelCls: lv.cls,
        orderCount: e.order_count || 0,
        creditCount: e.credit_charge_count || 0,
        points: Number(e.points) || 0,
        spentText: fmtMoney(e.total_spent),
        avgText: fmtMoney(e.avg_order),
        debtText: e.credit_balance > 0 ? fmtMoney(e.credit_balance) : '',
        lastVisitText: fmtDaysAgo(e.last_visit),
        daysSince: e.days_since_last_visit,
        atRisk: !!e.at_risk,
        visitHint: e.at_risk ? visitHint(e.days_since_last_visit) : '',
        firstVisitText: e.first_visit ? TimeFormat.cstDate(e.first_visit) : '',
      };
    });
    this.setData({
      loading: false,
      regulars: items,
      rawCount: items.length,
      // 汇总数字恒为全店口径
      vipCount: allVip,
      riskCount: allRisk,
      debtTotalText: fmtMoney(allDebt),
    });
  },

  onFilterChange: function (e) {
    var f = (e && e.detail && e.detail.value) || (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.filter);
    if (!f || f === this.data.filter) return;
    this.switchFilter({ currentTarget: { dataset: { filter: f } } });
  },

  switchFilter: function (e) {
    var f = (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.filter) || (e && e.detail && e.detail.value) || 'all';
    this.setData({ filter: f, expanded: '' });
    this._apply();
  },

  toggleDetail: function (e) {
    var name = e.currentTarget.dataset.name;
    this.setData({ expanded: this.data.expanded === name ? '' : name });
  },

  goPos: function () {
    // pos 不在 tabBar，switchTab 对非 tab 页必然 fail，改用 navigateTo
    wx.navigateTo({ url: '/pages/pos/pos' });
  },
});
