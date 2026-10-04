/**
 * 经营报告 — 每日/每周/月度经营状况与 AI 总结
 *
 * 数据来源:
 *   /reports/daily    — 今日经营快照 + 行动建议
 *   /reports/weekly   — 近7日汇总 + 健康评分
 *   /reports/trends   — 营业趋势 (支持 days 参数)
 *
 * 图表策略:
 *   纯 CSS 分组柱（_buildTrendBars），不依赖 canvas——
 *   原生 canvas 在部分真机上同层渲染失败会浮层错位。
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');

// ── 三 tab 文案（收敛前散落在 loadReport 的 6 个分支里，逐字保持不变）──
var TAB_RANGE_LABEL = { daily: '今日经营报告', weekly: '近7日经营报告', monthly: '近30日经营报告' };
var TAB_ERROR_TEXT = {
  daily: '今日报告加载失败，请下拉重试',
  weekly: '近7日报告加载失败，请下拉重试',
  monthly: '近30日报告加载失败，请下拉重试',
};
// 趋势降级提示：主报告成功而趋势失败时提示一次（核心指标仍可看）
var TREND_FALLBACK_NOTICE = '趋势数据加载失败，已显示核心指标';

Page({
  behaviors: [skinBehavior],

  data: {
    activeTab: 'daily',      // daily | weekly | monthly
    loading: true,
    dailyData: null,
    weeklyData: null,
    trendData: [],
    trendBars: [],           // 趋势分组柱（纯 CSS 渲染）
    canvasWidth: 0,
    canvasHeight: 0,

    // 渲染辅助
    rangeLabel: '今日经营报告',
    refreshTime: '',
    hasData: false,
    metrics: {
      revenueDisplay: '0.00',
      costDisplay: '0.00',
      profitDisplay: '0.00',
      wasteDisplay: '0.00',
      revenueChangePct: null,
      revenueChangeAbs: '',
      profitMargin: null,
    },
    salesRanking: [],
    maxRankQty: 1,
    wasteList: [],
    aiSummary: '',
    actionItems: [],
    showAdoption: false,
    adoptionAdopted: 0,
    adoptionTotal: 0,
    adoptionRate: 0,
    healthLevel: '',
    errorText: '',
  },

  onLoad: function () {
    this._seenReportDataVersion = app.getReportDataVersion();
    this.applySkinClass(app.resolveSkin());
    this.setData({ refreshTime: this._formatTime(new Date()) });
    this.loadReport('daily');
  },

  onShow: function () {
    var currentVersion = app.getReportDataVersion();
    if (this._seenReportDataVersion !== currentVersion) {
      this._seenReportDataVersion = currentVersion;
      this._tabCache = {};
      if (!this.data.loading) this.loadReport(this.data.activeTab);
      return;
    }
    // 如果 page 被回收(activeTab 已非初始 daily)或数据为空,重新加载当前 tab
    if (!this.data.loading && !this.data.hasData) {
      this.loadReport(this.data.activeTab);
    }
  },

  onPullDownRefresh: function () {
    var self = this;
    var tab = this.data.activeTab;
    this._tabCache = {};
    this._seenReportDataVersion = app.getReportDataVersion();
    this.loadReport(tab, function () {
      wx.stopPullDownRefresh();
      app.showToast('报告已更新', 'success');
    }, function () {
      wx.stopPullDownRefresh();
    });
  },

  // ── Tab 切换 ─────────────────────────────────────────

  switchTab: function (e) {
    var tab = e.currentTarget.dataset.tab;
    if (!tab || tab === this.data.activeTab) return;

    // 缓存当前 Tab 数据
    var oldTab = this.data.activeTab;
    this._tabCache = this._tabCache || {};
    this._tabCache[oldTab] = {
      dailyData: this.data.dailyData,
      weeklyData: this.data.weeklyData,
      trendData: this.data.trendData,
      metrics: this.data.metrics,
      salesRanking: this.data.salesRanking,
      maxRankQty: this.data.maxRankQty,
      wasteList: this.data.wasteList,
      aiSummary: this.data.aiSummary,
      actionItems: this.data.actionItems,
      healthLevel: this.data.healthLevel,
      rangeLabel: this.data.rangeLabel,
      hasData: this.data.hasData,
      errorText: this.data.errorText,
      showAdoption: this.data.showAdoption,
      adoptionAdopted: this.data.adoptionAdopted,
      adoptionTotal: this.data.adoptionTotal,
      adoptionRate: this.data.adoptionRate,
    };

    var cached = this._tabCache[tab];
    if (cached) {
      // 有缓存：直接恢复（合并为一次 setData 避免批处理丢弃 activeTab）
      this.setData({
        activeTab: tab,
        hasData: cached.hasData,
        loading: false,
        dailyData: cached.dailyData,
        weeklyData: cached.weeklyData,
        trendData: cached.trendData,
        metrics: cached.metrics,
        salesRanking: cached.salesRanking,
        maxRankQty: cached.maxRankQty,
        wasteList: cached.wasteList,
        aiSummary: cached.aiSummary,
        actionItems: cached.actionItems,
        healthLevel: cached.healthLevel,
        rangeLabel: cached.rangeLabel,
        errorText: cached.errorText || '',
        showAdoption: cached.showAdoption,
        adoptionAdopted: cached.adoptionAdopted,
        adoptionTotal: cached.adoptionTotal,
        adoptionRate: cached.adoptionRate,
      });
      this._renderDerived();
    } else {
      // 无缓存：发起请求（合并 activeTab + loading 为一次 setData）
      this.setData({ activeTab: tab, loading: true, hasData: false });
      this.loadReport(tab);
    }
  },

  // ── 数据加载 ─────────────────────────────────────────

  /**
   * 加载指定 tab 的报告。三个 tab 的请求形状与文案各异，但三态流转相同，
   * 统一收敛到 _loadTab；这里只负责按 tab 组装 loader。
   * @param {string}   tab       - 'daily' | 'weekly' | 'monthly'
   * @param {function} onSuccess - 成功回调（渲染完成后调用；下拉刷新用它收动画）
   * @param {function} onError   - 失败回调
   */
  loadReport: function (tab, onSuccess, onError) {
    var self = this;
    var tabName = tab || this.data.activeTab || 'daily';
    // app.request 依赖 app 作为 this，不能脱离对象直接调用。
    var req = function (options) { return app.request(options); };
    var label = TAB_RANGE_LABEL[tabName] || TAB_RANGE_LABEL.daily;
    // 失败结果统一在此组装（三 tab 仅文案与趋势兜底不同）
    var fail = function (trendData) {
      return { ok: false, payload: { trendData: trendData, rangeLabel: label, errorText: TAB_ERROR_TEXT[tabName] } };
    };
    var loader;

    if (tabName === 'daily') {
      // 今日报告 + 近7日趋势
      loader = function () {
        return Promise.all([
          req({ url: '/reports/daily' }).catch(function () { return null; }),
          req({ url: '/reports/trends?days=7' }).catch(function () { return null; }),
        ]).then(function (results) {
          var daily = results[0], trends = results[1] || [];
          if (!daily) return fail(trends);
          return { ok: true, render: 'daily', notice: results[1] ? '' : TREND_FALLBACK_NOTICE,
            payload: { dailyData: daily, trendData: trends,
              rangeLabel: label + ' · ' + (daily.date || ''),
              refreshTime: self._formatTime(new Date()) } };
        });
      };
    } else if (tabName === 'weekly') {
      // 周报 + 近7日趋势（周报自带 daily_trends 时优先）
      loader = function () {
        return Promise.all([
          req({ url: '/reports/weekly' }).catch(function () { return null; }),
          req({ url: '/reports/trends?days=7' }).catch(function () { return null; }),
        ]).then(function (results) {
          var weekly = results[0];
          var trends = weekly && weekly.daily_trends ? weekly.daily_trends : (results[1] || []);
          if (!weekly) return fail(trends);
          return { ok: true, render: 'weekly',
            notice: (weekly.daily_trends || results[1]) ? '' : TREND_FALLBACK_NOTICE,
            payload: { weeklyData: weekly, trendData: trends,
              rangeLabel: label + ' · ' + (weekly.period || ''),
              refreshTime: self._formatTime(new Date()) } };
        });
      };
    } else {
      // 近30日月报：调用后端 /reports/monthly 端点（趋势只取月报自带）
      loader = function () {
        return req({ url: '/reports/monthly' })
          .catch(function () { return null; })
          .then(function (monthly) {
            if (!monthly) return fail([]);
            var trends = (monthly.daily_trends && monthly.daily_trends.length) ? monthly.daily_trends : [];
            return { ok: true, render: 'weekly',
              payload: { weeklyData: monthly, trendData: trends,
                rangeLabel: label + ' · ' + (monthly.period || ''),
                refreshTime: self._formatTime(new Date()) } };
          });
      };
    }

    this._loadTab(tabName, loader, onSuccess, onError);
  },

  /**
   * 六 tab 三态样板收敛：daily/weekly/monthly × 成功/失败 原本手动重复 6 次，
   * 统一在此处理 loading→(成功|失败) 流转。
   * loader 返回 Promise<tabResult>：
   *   { ok: true,  render: 'daily'|'weekly', payload: {..setData 字段..}, notice?: 'toast 文案' }
   *   { ok: false, payload: {..错误态 setData 字段（含 errorText）..} }
   * 对外行为不变：setData 字段名、渲染回调顺序（render → _renderDerived → onSuccess /
   * _renderDerived → onError）、防竞态（seq + activeTab 双重判定）均与原实现一致。
   */
  _loadTab: function (tabName, loader, onSuccess, onError) {
    var self = this;
    this._reportRequestSeq = (this._reportRequestSeq || 0) + 1;
    var requestSeq = this._reportRequestSeq;
    var isStale = function () { return requestSeq !== self._reportRequestSeq || self.data.activeTab !== tabName; };

    // 合并 activeTab + loading 为一次 setData
    this.setData({ activeTab: tabName, loading: true, hasData: false, errorText: '' });

    loader().then(function (res) {
      if (isStale()) return;
      var ok = !!(res && res.ok);
      // 趋势降级提示：仅核心数据成功而趋势失败时提示一次（与原各 tab 内联逻辑一致）
      if (ok && res.notice) wx.showToast({ title: res.notice, icon: 'none' });
      self.setData(Object.assign({ loading: false, hasData: ok }, (res && res.payload) || {}));
      if (ok && res.render === 'daily') self._renderDaily();
      else if (ok && res.render === 'weekly') self._renderWeekly();
      self._renderDerived();
      if (ok) { if (onSuccess) onSuccess(); }
      else if (onError) onError();
    });
  },

  // ── 渲染派生数据 (图表、通用派生) ─────────────────────

  _renderDerived: function () {
    this._buildTrendBars();
  },

  // 趋势数据 → 纯 CSS 分组柱（营业额+毛利双柱，替代原 canvas 折线图）
  _buildTrendBars: function () {
    var data = this.data.trendData || [];
    if (!data.length) { this.setData({ trendBars: [] }); return; }

    var maxVal = 1;
    data.forEach(function (d) {
      maxVal = Math.max(maxVal, Number(d.revenue) || 0, Number(d.profit) || 0);
    });

    var bars = data.map(function (d, i) {
      var rev = Math.max(0, Number(d.revenue) || 0);
      var prof = Math.max(0, Number(d.profit) || 0);
      var label = String(d.date || '').slice(-5);   // 'MM-DD'；无日期退化为序号
      return {
        label: label || (i + 1) + '',
        revPct: Math.max(rev > 0 ? 4 : 0, Math.round(rev / maxVal * 100)),
        profPct: Math.max(prof > 0 ? 4 : 0, Math.round(prof / maxVal * 100)),
      };
    });
    this.setData({ trendBars: bars });
  },

  // ── 渲染今日数据 ─────────────────────────────────────

  _renderDaily: function () {
    var d = this.data.dailyData;
    if (!d) return;

    var changePct = (d.revenue_change_pct !== undefined && d.revenue_change_pct !== null)
      ? Number(d.revenue_change_pct) : null;
    var changeAbs = (d.revenue !== undefined && d.yesterday_revenue !== undefined)
      ? (Number(d.revenue) - Number(d.yesterday_revenue)) : 0;

    this.setData({
      metrics: {
        revenueDisplay: this._money(d.revenue),
        costDisplay: this._money(d.cost),
        profitDisplay: this._money(d.estimated_gross_profit != null ? d.estimated_gross_profit : d.profit),
        wasteDisplay: this._money(d.waste_amount || 0),
        revenueChangePct: changePct,
        revenueChangeAbs: this._pct(changePct) + (changeAbs !== 0 ? ' ¥' + this._money(Math.abs(changeAbs)) : ''),
        profitMargin: d.revenue > 0
          ? this._pct((Number(d.estimated_gross_profit != null ? d.estimated_gross_profit : d.profit || 0) / Number(d.revenue) * 100)) : null,
      },
      salesRanking: this._formatRanking(d.top_products || []),
      wasteList: this._formatSlowList(d.slow_moving || []),
      aiSummary: d.ai_summary || '',
      actionItems: d.action_items || [],
      showAdoption: (d.recommendation_total && d.recommendation_total > 0),
      adoptionAdopted: d.recommendation_adopted || 0,
      adoptionTotal: d.recommendation_total || 0,
      adoptionRate: d.recommendation_total
        ? Math.round((d.recommendation_adopted || 0) / d.recommendation_total * 100) : 0,
    });

    this._calcMaxRankQty(d.top_products || []);
  },

  // ── 渲染周报数据 ─────────────────────────────────────

  _renderWeekly: function () {
    var w = this.data.weeklyData;
    if (!w) return;

    var changePct = (w.revenue_change_pct !== undefined && w.revenue_change_pct !== null)
      ? Number(w.revenue_change_pct) : null;

    this.setData({
      metrics: {
        revenueDisplay: this._money(w.week_revenue),
        costDisplay: this._money(w.week_purchase_cost != null ? w.week_purchase_cost : Number(w.week_revenue || 0) - Number(w.week_profit || 0)),
        profitDisplay: this._money(w.week_gross_profit != null ? w.week_gross_profit : w.week_profit),
        wasteDisplay: this._money(this._sumWasteAmount(w.waste_ranking || [])),
        revenueChangePct: changePct,
        revenueChangeAbs: this._pct(changePct),
        profitMargin: (w.week_revenue > 0)
          ? this._pct((Number(w.week_gross_profit != null ? w.week_gross_profit : w.week_profit || 0) / Number(w.week_revenue) * 100)) : null,
      },
      salesRanking: this._formatRanking(w.sales_ranking || []),
      wasteList: this._formatWasteList(w.waste_ranking || []),
      aiSummary: w.ai_summary || '',
      actionItems: [],
      showAdoption: (w.recommendation_total && w.recommendation_total > 0),
      adoptionAdopted: w.recommendation_adopted || 0,
      adoptionTotal: w.recommendation_total || 0,
      adoptionRate: w.recommendation_total
        ? Math.round((w.recommendation_adopted || 0) / w.recommendation_total * 100) : (w.adoption_rate || 0),
      healthLevel: this._healthLevel(w.health_score),
    });

    this._calcMaxRankQty(w.sales_ranking || []);
  },

  // ── 跳转语音记账 ─────────────────────────────────────

  goVoice: function () {
    wx.switchTab({ url: '/pages/voice/voice' });
  },

  // ── 工具方法 ─────────────────────────────────────────

  _formatRanking: function (list) {
    return (list || []).map(function (item) {
      var revenue = Number(item.revenue) || 0;
      return {
        product_id: item.product_id,
        product_name: item.product_name || '未命名商品',
        qty: Number(item.qty) || 0,
        revenue: revenue,
        revenueDisplay: revenue.toFixed(2),
      };
    });
  },

  _formatWasteList: function (list) {
    return (list || []).map(function (item) {
      var amount = Number(item.amount) || 0;
      return {
        product_id: item.product_id,
        product_name: item.product_name || '未命名商品',
        qty: Number(item.qty) || 0,
        amount: amount,
        amountDisplay: amount.toFixed(2),
      };
    });
  },

  _formatSlowList: function (list) {
    return (list || []).map(function (item) {
      return {
        product_id: item.product_id,
        product_name: item.product_name || '未命名商品',
        stock_qty: Number(item.stock_qty) || 0,
      };
    });
  },

  _calcMaxRankQty: function (list) {
    var max = 1;
    (list || []).forEach(function (item) {
      var q = Number(item.qty) || 0;
      if (q > max) max = q;
    });
    this.setData({ maxRankQty: max });
  },

  _sumWasteAmount: function (list) {
    var total = 0;
    (list || []).forEach(function (item) {
      total += Number(item.amount) || 0;
    });
    return total;
  },

  _money: function (value) {
    var num = Number(value) || 0;
    return num.toFixed(2);
  },

  _pct: function (value) {
    var num = Number(value) || 0;
    var prefix = num > 0 ? '+' : '';
    return prefix + num.toFixed(1) + '%';
  },

  _healthLevel: function (score) {
    var s = Number(score) || 0;
    if (s >= 85) return '经营状况优秀,继续保持';
    if (s >= 70) return '经营状况良好,小幅优化';
    if (s >= 60) return '经营状况一般,需关注异常';
    if (s > 0) return '经营状况偏弱,建议改进';
    return '暂未评分';
  },

  _formatTime: function (date) {
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    var y = date.getFullYear();
    var m = pad(date.getMonth() + 1);
    var d = pad(date.getDate());
    var hh = pad(date.getHours());
    var mm = pad(date.getMinutes());
    return y + '-' + m + '-' + d + ' ' + hh + ':' + mm;
  },
});
