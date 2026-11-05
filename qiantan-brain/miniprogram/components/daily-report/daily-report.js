/**
 * daily-report 首页「今日经营日报」卡片组件（PRD: docs/prd-daily-report-push.md R1）
 *
 * 打开小程序即见的今日经营要点摘要，本地聚合 GET /advice/daily（PRD 明确不新增后端）：
 *   ① 环境摘要一行（响应 env_summary：最高温 / 降雨概率 / 周末或工作日）；
 *   ② 最多 3 条建议（confidence 降序，MVP 取舍规则见 PRD §7 开放问题）；
 *   ③ 「查看全部建议 →」入口，跳 AI 参谋页（tabBar，switchTab）。
 *
 * 容错（后端未就绪/断网）：接口失败静默隐藏整卡（visible=false），不影响首页其他内容；
 * 无建议数据时展示空态「今日暂无特别提示」。
 *
 * 缓存：60s storage 缓存优先（PRD 验收：缓存优先 1 秒内展示），且带当日日期键——
 * 00 点后昨日缓存即失效不渲染（P2）；/advice/daily 当日幂等
 * （后端按 商户+商品+当天 去重更新），后台刷新不会重复落库。
 *
 * R4 闭环：点击单条建议 → 经 utils/push.setAdvisorAnchor 中转（switchTab 不能带参）
 * → 参谋页定位并高亮该建议卡。
 */
var app = getApp();
var push = require('../../utils/push');

// 修复（MOD-24）：缓存键按商户隔离——原全局固定键在换账号/切员工后 60 秒内
// 会渲染上一位摊主的商品建议与建议把握度（跨账号数据串显），与首页主缓存
// homeCacheKey(merchantId) 的隔离原则对齐。
function cacheKey() {
  var merchantId = '';
  try { merchantId = getApp().getMerchantId() || 'anon'; } catch (e) {}
  return 'qt_daily_report_cache_' + merchantId;
}
var CACHE_TTL = 60000; // 60 秒

/** 本地当日日期键（YYYY-MM-DD）：缓存写入时一并落键，读取时比对——00 点后昨日缓存即失效 */
function todayKey() {
  var d = new Date();
  var m = ('0' + (d.getMonth() + 1)).slice(-2);
  var day = ('0' + d.getDate()).slice(-2);
  return d.getFullYear() + '-' + m + '-' + day;
}

Component({
  data: {
    // 整卡显隐：初始不渲染，数据（或缓存）就绪/空态才显示；加载失败保持隐藏
    visible: false,
    envText: '',  // 环境摘要一行（JS 端拼好，WXML 直接渲染）
    items: [],    // [{recommendation_id, product_name, suggestion, confidence}]
  },

  lifetimes: {
    attached: function () {
      this._bootstrap();
    },
  },

  methods: {
    /** 缓存优先：60s 内且同一天的缓存直接用（该接口有落库副作用，省一次是一次） */
    _bootstrap: function () {
      var cached = null;
      try { cached = wx.getStorageSync(cacheKey()); } catch (e) {}
      // P2：TTL 之外加当日日期键比对——00 点后不再拿昨日缓存渲染「今日」日报
      if (cached && cached.ts && (Date.now() - cached.ts < CACHE_TTL) && cached.day === todayKey()) {
        this._render(cached);
        return;
      }
      this._fetch();
    },

    _fetch: function () {
      var self = this;
      app.request({ url: '/advice/daily', silentError: true }).then(function (d) {
        var payload = self._aggregate(d);
        try {
          wx.setStorageSync(cacheKey(), { ts: Date.now(), day: todayKey(), envText: payload.envText, items: payload.items });
        } catch (e) {}
        self._render(payload);
      }).catch(function () {
        // 静默隐藏（后端未就绪/断网），不影响首页其他内容
        self.setData({ visible: false });
      });
    },

    /**
     * 对外刷新入口（首页下拉刷新等场景接线，能力先行）：
     * 绕过 60s 缓存直接重拉 /advice/daily 并重渲染；失败走既有静默隐藏逻辑。
     */
    refresh: function () {
      this._fetch();
    },

    /**
     * 聚合 /advice/daily 响应：
     * { recommendations: [{product_name, suggestion, confidence, recommendation_id, ...}],
     *   env_summary: {temp_high, rainfall_prob, is_weekend, is_holiday}, ... }
     * 冷启动响应同样带 env_summary 与 recommendations（引导建议），结构一致可直接渲染。
     */
    _aggregate: function (d) {
      var env = (d && d.env_summary) || null;
      var parts = [];
      if (env) {
        if (env.temp_high !== undefined && env.temp_high !== null) parts.push('最高 ' + env.temp_high + '°');
        if (env.rainfall_prob !== undefined && env.rainfall_prob !== null) parts.push('降雨概率 ' + env.rainfall_prob + '%');
        parts.push(env.is_weekend ? '周末客流' : '工作日');
      }

      var recs = ((d && d.recommendations) || []).slice();
      recs.sort(function (a, b) { return (Number(b.confidence) || 0) - (Number(a.confidence) || 0); });
      var items = recs.slice(0, 3).map(function (r) {
        return {
          recommendation_id: r.recommendation_id || '',
          product_name: r.product_name || '商品',
          suggestion: r.suggestion || '',
          confidence: Number(r.confidence) || 0,
        };
      });
      return { envText: parts.join(' · '), items: items };
    },

    _render: function (payload) {
      this.setData({
        visible: true,
        envText: (payload && payload.envText) || '',
        items: (payload && payload.items) || [],
      });
    },

    /** 点单条建议 → 参谋页定位该建议（R4；锚点经 storage 中转） */
    onItemTap: function (e) {
      var ds = (e && e.currentTarget && e.currentTarget.dataset) || {};
      push.setAdvisorAnchor(ds.id || ds.name || '');
      wx.switchTab({ url: '/pages/advisor/advisor' });
    },

    /** 「查看全部建议 →」 */
    onViewAll: function () {
      wx.switchTab({ url: '/pages/advisor/advisor' });
    },
  },
});
