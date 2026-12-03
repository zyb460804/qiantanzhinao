/**
 * AI参谋页面 — 经营建议 + 沙盘模拟 (v3.0 数据驱动)
 * 主动推送不再硬编码 → 基于真实数据动态生成。
 */
var app = getApp();
var ui = require('../../utils/ui');
var streamText = require('../../utils/stream-text').streamText;
var PushRules = require('../../utils/push-rules');
var weatherForecasting = require('../../utils/weather-forecasting');
// 经营日报主动触达（PRD R2 授权时机② / R4 落地锚点中转）
var push = require('../../utils/push');
var haptic = require('../../utils/haptic');
var TimeFormat = require('../../utils/time-format');
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],
  data: {
    skin: 'noon',
    skinLabel: '',
    recommendations: [],
    recommendationIds: [],
    envSummary: null,
    activePush: [],          // 数据驱动, 每次 loadAdvice 重建
    pushLoading: true,
    saysText: '',
    envError: false,        // 环境条 API 失败时的降级标记
    feedbackMap: {},        // { recommendation_id: 'helpful' | 'not_helpful' }
    anchorIndex: -1,        // R4 落地定位：命中的建议下标（-1 无高亮；2 秒后复位）

    // AI 可执行动作
    aiActions: [],
    aiActionsHiddenCount: 0,   // 未声明时首帧求值 activePush.length + aiActions.length + undefined → NaN
    aiHistory: [],
    // 布局 v9：长页折叠 —— 建议 / 动作记录默认 Top3，展开后全部可见（仅新增布尔，不改动业务字段）
    recsExpanded: false, historyExpanded: false,

    // 大赛路演：AI 经营军师实时问答。
    // demo:true —— 预置卡内容为硬编码演示文案（含虚构精度数字），未运行任何
    // 模型；徽标与 toast 按此标记如实呈现「示例问答」，不冒充真实推演结果
    //（真实问数走 askFree → /advisor/ask，「已推演」只用于该路径）。
    qaPresets: [
      {
        tag: '暴雨防损',
        demo: true,
        q: '明天预计中到大雨，叶菜怎么进货才能保本不烂？',
        analysis: '气象感知模型推算明日降雨概率 85%，晚市客流预计减少 40%，且高温高湿导致叶菜货架期缩短至 6 小时以内。',
        strategy: '易损叶菜类（青菜、生菜、空心菜）进货量按报童最优模型下调 35%；主推耐储根茎类（土豆、胡萝卜）；早市前打包整捆特惠速销。',
        benefit: '预计减少单日报损 ¥128.50，保持综合毛利率在 28.5% 水平。',
        actionBtn: '一键将下调方案同步至采购清单',
        action: 'purchase_adjust'
      },
      {
        tag: '价格战破局',
        demo: true,
        q: '隔壁摊位西红柿降价至1.5元，我是否跟进降价？',
        analysis: '博弈模型测算：对手进货渠道为尾批残次果，若盲目跟降至 1.5 元（进价1.3元）毛利将归零。',
        strategy: '拒绝低价恶性内卷。主打优质沙瓤果（标价2.5元），同步推出「西红柿2斤 + 新鲜土鸡蛋1盒」立减3元连带套餐。',
        benefit: '守住单品高品质毛利，带动副食连带动销提升 32%。',
        actionBtn: '一键生成连带销售特惠标签',
        action: 'bundle_sale'
      },
      {
        tag: '临期清仓',
        demo: true,
        q: '下午5点还有40斤大白菜没卖完，怎么阶梯降价收摊？',
        analysis: '动态定价引擎显示离收市仅剩 2 小时，当前自然走量仅能消化 12 斤，剩余 28 斤隔夜损耗率将达 60%。',
        strategy: '17:00 启动第一梯次 8 折清货（1.6元/斤）；18:00 启动「买二送一」（折合1.2元/斤，仍高于进货成本0.8元）。',
        benefit: '预计 18:45 前实现 95% 出清，收市报损降为 0，净回笼现金 ¥56.00。',
        actionBtn: '一键应用晚市阶梯清货定价',
        action: 'evening_clear'
      }
    ],
    selectedQaIndex: -1,
    currentQa: null,
    // 预置问答答案文案是写死的演示内容：仅开发版默认展示，
    // 体验版/正式版点示例问题会真跑一次问数（POST /advisor/ask）
    demoBuild: false,
    freeQuestion: '', askSubmitting: false,
    // C / P2-5：t-chat-sender 只保留发送按钮，去掉默认的图片/附件上传面板（本页无上传链路）
    senderPresets: [{ name: 'send', type: 'icon' }],
  },

  // R4 落地闭环：订阅消息点击直接带 query 打开本页（页面新建时 onLoad 生效），
  // 参数 recommendation_id 优先，也接受建议对应商品名（product）。
  // P1-2 修复：不再在 onLoad 申请订阅授权——无用户手势，真机 wx.requestSubscribeMessage
  // 直接 fail；改到本页首个被点到的卡片交互（各 tap handler 入口调 _maybeRequestPushConsent）。
  onUnload: function () {
    // A1-03：显式取消流式打字 cancel 对象与锚点高亮定时器
    // （page-cleanup 仅覆盖 TIMER_KEYS，_saysTimerId 是 {cancel} 对象、_anchorTimer 原不在白名单）
    this._clearSaysTimer();
    if (this._anchorTimer) { clearTimeout(this._anchorTimer); this._anchorTimer = null; }
    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）
    require('../../utils/page-cleanup').cleanup(this);
    this._addBusy = false; // N5：请求在途时卸载，释放写操作锁
  },

  onLoad: function (options) {
    var anchor = (options && (options.recommendation_id || options.product)) || '';
    if (anchor) this._pendingAnchor = anchor;
    var demoBuild = !!(app.isDevBuild && app.isDevBuild());
    this.setData({ demoBuild: demoBuild });
    if (demoBuild && this.data.qaPresets && this.data.qaPresets.length) {
      this.setData({ currentQa: this.data.qaPresets[0], selectedQaIndex: 0 });
    }
  },

  onShow: function () {
    var skin = app.resolveSkin();
    this.applySkin(skin);
    this.setData({ skinLabel: app.getSkinLabel(skin) });
    // R4：首页日报卡片点单条建议 → switchTab 不能带参，锚点经 storage 中转（take 即清）
    var stored = push.takeAdvisorAnchor();
    if (stored) this._pendingAnchor = stored;
    this.loadAdvice();
  },

  // ── 订阅消息自然授权时机②（PRD R2）：本页首个被点到的卡片交互时问一次，问过不再问 ──
  // P1-2 修复：时机从 onLoad（无手势，真机必 fail）改到首个卡片 tap；且
  // markAdvisorAskedOnce 不再发起前同步写入——由 utils/push 在 requestSubscribeMessage
  // success 回调（对话框真实弹出且用户已应答）里经 opts.onAsked 回写，弹窗没弹出来
  // 就不算消费掉这次时机。（拒绝过/允许过由 push 的 declined/accepted 标记兜底。）
  // try-catch + catch 双保险静默：授权链路任何异常都不影响参谋页主流程。
  _maybeRequestPushConsent: function () {
    if (this._pushConsentGestureUsed) return;  // 本页只触发一次：多个 handler 入口共享
    this._pushConsentGestureUsed = true;
    if (push.isAdvisorAskedOnce()) return;     // 跨会话：问过就不再问
    try {
      push.requestPushConsent({
        onAsked: function () { push.markAdvisorAskedOnce(); },
      }).catch(function () { /* 静默 */ });
    } catch (e) { /* 静默 */ }
  },

  /**
   * R4 锚点定位：数据就绪后滚动到目标建议卡并高亮 2 秒。
   * 匹配优先 recommendation_id，退化为商品名；数据未就绪/无匹配时保留
   * _pendingAnchor，待下次 onShow 数据回来再试。
   */
  _tryLocateAnchor: function () {
    var anchor = this._pendingAnchor;
    var recs = this.data.recommendations;
    if (!anchor || !recs.length) return;
    var idx = -1;
    for (var i = 0; i < recs.length; i++) {
      var r = recs[i];
      if ((r.recommendation_id && r.recommendation_id === anchor) || (r.product_name && r.product_name === anchor)) {
        idx = i;
        break;
      }
    }
    if (idx < 0) return;
    this._pendingAnchor = '';
    var self = this;
    wx.nextTick(function () {
      wx.pageScrollTo({
        selector: '#advice-' + idx,
        duration: 300,
        offsetTop: -90, // 顶部留出呼吸空间，卡片不完全贴顶
        fail: function () { /* 定位失败不影响浏览 */ },
      });
      self.setData({ anchorIndex: idx });
      if (self._anchorTimer) clearTimeout(self._anchorTimer);
      self._anchorTimer = setTimeout(function () {
        self.setData({ anchorIndex: -1 });
        self._anchorTimer = null;
      }, 2000);
    });
  },

  // advisor.json 已开启 enablePullDownRefresh，必须实现 handler，
  // 否则下拉加载动画悬挂且不刷新数据
  onPullDownRefresh: function () {
    // 修复（MOD-76）：等请求完成再收动画（原同步 stopPullDownRefresh 用户得不到刷新反馈）
    this.loadAdvice().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  onHide: function () {
    this._clearSaysTimer();
    if (this._anchorTimer) { clearTimeout(this._anchorTimer); this._anchorTimer = null; }
  },

  _clearSaysTimer: function () {
    // streamText 返回 {cancel: function} 对象,不是 timer id,必须调 .cancel()
    if (this._saysTimerId && typeof this._saysTimerId.cancel === 'function') {
      this._saysTimerId.cancel();
    }
    this._saysTimerId = null;
  },

  // ── 每日建议 + 主动推送 (数据驱动) ────────
  loadAdvice: function () {
    var self = this;
    this.setData({ pushLoading: true });

    // 并行获取多源数据构建推送卡片（返回 Promise 供下拉刷新等待）
    return Promise.all([
      app.request({ url: '/advice/daily' }).catch(function () { return null; }),
      app.request({ url: '/twin/dashboard' }).catch(function () { return null; }),
      app.request({ url: '/env/today', data: { city: app.getCity() } }).catch(function () { return null; }),
      app.request({ url: '/voice/today-count' }).catch(function () { return null; }),
      app.request({ url: '/ai-actions/pending' }).catch(function () { return null; }),
      // 低库存规则的数据源（与 index 页共用统一规则引擎，需同一份库存输入）
      app.request({ url: '/inventory/current' }).catch(function () { return null; }),
    ]).then(function (results) {
      var advice = results[0];
      var dashboard = results[1];
      var weather = results[2];
      var voiceCount = results[3] ? (Number(results[3].today_count) || 0) : null;
      var pendingActions = results[4] || [];
      var inventory = Array.isArray(results[5]) ? results[5] : [];

      var recs = advice ? (advice.recommendations || []) : [];
      var ids = advice ? (advice.recommendation_ids || []) : [];
      var env = advice ? (advice.env_summary || null) : null;

      // 修复（MOD-72）：环境条只吃 advice.env_summary——/advice/daily 失败而
      // /env/today 成功时明明有天气数据却不渲染（两个分支都不命中）。现在
      // advice 缺失时用 weather 构造展示；两者皆无才置占位与「暂不可用」态。
      var envError = !weather;
      if (!env && weather) {
        var wh = Number(weather.temp_high);
        env = {
          temp_high: isFinite(wh) ? wh : '--',
          rainfall_prob: Number(weather.rainfall_prob) || 0,
          is_weekend: !!weather.is_weekend,
        };
      } else if (envError && !env) {
        env = { temp_high: '--', rainfall_prob: 0, is_weekend: false };
      }

      // 数据驱动的主动推送：消费统一规则引擎 utils/push-rules（与 index 待办同源），
      // 仅做 advisor 版样式映射（severity → push-card tone）
      var pushCards = PushRules.buildPushCards({
        dashboard: dashboard,
        inventory: inventory,
        weather: weather,
        voiceCount: voiceCount,
      }).map(function (c) {
        return {
          id: c.id,
          tone: c.severity === 'danger' ? 'warn' : c.severity,
          icon: c.icon,
          title: c.title,
          desc: c.desc,
          cta: c.cta,
          route: c.route,
        };
      });

      // 美化 AI 动作卡片
      var aiCards = (pendingActions || []).map(function (a) {
        return self._beautifyAiAction(a);
      });

      // v5 渲染上限防御（2026-10-24 实测 128 建议/239 动作把页面撑爆）：
      // 单页最多渲染 12 条建议 / 5 个待办，超出折叠计数；全量数据保留供「加入采购」。
      var MAX_RECS = 12, MAX_ACTIONS = 5;

      var threeKeyTasks = weatherForecasting.generateThreeKeyTasks(
        weather,
        { expiringCount: (dashboard && dashboard.expiring_count) || 0 },
        { overdueCount: (dashboard && dashboard.overdue_credit_count) || 0, totalDebtAmount: (dashboard && dashboard.credit_balance) || 0 }
      );

      self.setData({
        recommendations: recs,
        recommendationIds: ids,
        recsVisible: recs.slice(0, MAX_RECS),
        recsHiddenCount: Math.max(0, recs.length - MAX_RECS),
        envSummary: env,
        envError: envError,
        activePush: pushCards,
        threeKeyTasks: threeKeyTasks,
        pushLoading: false,
        aiActions: aiCards.slice(0, MAX_ACTIONS),
        aiActionsHiddenCount: Math.max(0, aiCards.length - MAX_ACTIONS),
      }, function () {
        // R4：渲染完成后尝试锚点定位（有 _pendingAnchor 才动作，无则空跑）
        self._tryLocateAnchor();
      });

      // 小智开口
      var name = (app.globalData.merchantName || '老板').replace(/摊$/, '');
      var taskCount = pushCards.length + aiCards.length;
      if (taskCount === 0) taskCount = recs.length || 0;
      self.saysReply(name + '，我帮你盘了一下，今天这 ' + taskCount + ' 件事最要紧');

      // 加载效果复盘（不阻塞主流程）
      self.loadAiHistory();
    }).catch(function () {
      self.setData({ pushLoading: false });
      app.logError('advisor/loadAdvice', '加载建议失败', { silent: true });
      wx.showToast({ title: '建议没加载出来，请检查网络后下拉刷新', icon: 'none' });
    });
  },

  // ── 推送规则引擎已收敛至 utils/push-rules.js（与 index 页共用同一实现）──

  // ── 效果复盘：加载已执行的 AI 动作历史 ────────
  loadAiHistory: function () {
    var self = this;
    app.request({ url: '/ai-actions/history', data: { limit: 5 } }).then(function (data) {
      var items = (data || []).filter(function (a) { return a.status !== 'pending'; });
      var history = items.slice(0, 5).map(function (a) {
        var typeMap = {
          price: '改价', purchase: '采购', clearance: '清货', lock_batch: '锁定',
          // 语音问经营（2026-11）：parse-text/upload 转调军师问数时记的审计行
          advisor_ask: '问军师',
        };
        var label = typeMap[a.action_type] || a.action_type;
        var statusText = a.status === 'executed' ? '已执行' : a.status === 'rejected' ? '已忽略' : a.status === 'failed' ? '失败' : a.status;
        var resultText = '';
        if (a.result) {
          if (a.result.list_id) resultText = '生成采购单 #' + a.result.item_count + '项';
          else if (a.result.updated) resultText = '更新' + a.result.updated + '个SKU';
          else if (a.result.batch_id) resultText = '批次已锁定';
          else if (a.result.error) resultText = '错误: ' + a.result.error.slice(0, 30);
        }
        return {
          id: a.id,
          typeLabel: label,
          title: a.title || '',
          statusText: statusText,
          statusClass: a.status,
          resultText: resultText,
          executedAt: a.executed_at ? TimeFormat.cstTime(a.executed_at) : '',
        };
      });
      self.setData({ aiHistory: history });
    }).catch(function () { /* 静默处理 */ });
  },

  // 布局 v9：建议 / 动作记录折叠开关（只翻转布尔，不改动问答链路/t-chat 组件接入）
  toggleRecs: function () {
    var expanded = !this.data.recsExpanded;
    this.setData({ recsExpanded: expanded });
    // 默认只渲染前 3 条时锚点可能落在折叠区，展开后补一次定位
    if (expanded && this._pendingAnchor) this._tryLocateAnchor();
  },
  toggleHistory: function () { this.setData({ historyExpanded: !this.data.historyExpanded }); },

  // ── AI 动作卡片美化 ──────────────────────
  _beautifyAiAction: function (a) {
    var typeMap = {
      // MOD-78：icon 名对齐 icon 组件全集（tag/lock/info 均不存在，渲染空白）
      price: { label: '改价', icon: 'chart', tone: 'info' },
      purchase: { label: '采购', icon: 'cart', tone: 'green' },
      clearance: { label: '清货', icon: 'bulb', tone: 'warn' },
      lock_batch: { label: '锁定', icon: 'check', tone: 'warn' },
    };
    var meta = typeMap[a.action_type] || { label: a.action_type, icon: 'help', tone: 'info' };
    var payload = a.payload || {};

    // 根据动作类型生成摘要描述
    var desc = '';
    if (a.action_type === 'price' && payload.sku_name) {
      desc = payload.sku_name + '：¥' + (payload.old_price || '?') + ' → ¥' + payload.new_price;
    } else if (a.action_type === 'purchase') {
      var cnt = payload.items ? payload.items.length : 0;
      desc = '采购' + cnt + '项商品，预估¥' + (payload.total_cost || '?');
    } else if (a.action_type === 'clearance') {
      var n = payload.skus ? payload.skus.length : 0;
      desc = '临期清货，共' + n + '个SKU降价处理';
    } else if (a.action_type === 'lock_batch') {
      desc = '锁定批次 ' + (payload.batch_no || '') + '：' + (payload.reason || '食品安全风险');
    } else {
      desc = JSON.stringify(payload).slice(0, 60);
    }

    return {
      id: a.id,
      actionType: a.action_type,
      typeLabel: meta.label,
      icon: meta.icon,
      tone: meta.tone,
      title: a.title || 'AI建议动作',
      desc: desc,
      createdAt: a.created_at || '',
    };
  },

  // ── 执行 AI 动作 ──────────────────────────
  executeAiAction: function (e) {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子
    var self = this;
    var actionId = e.currentTarget.dataset.id;
    if (!actionId) return;

    ui.confirm({
      title: '确认执行',
      content: '执行后将立即生效，确定吗？',
      confirmText: '执行',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      wx.showLoading({ title: '执行中…' });
      app.request({
        url: '/ai-actions/' + actionId + '/execute',
        method: 'POST',
        data: { status: 'executed' },
      }).then(function () {
        wx.hideLoading();
        // 从列表中移除已执行的动作
        var remaining = self.data.aiActions.filter(function (a) { return a.id !== actionId; });
        self.setData({ aiActions: remaining });
        // app.request 只 resolve 信封 data 层，message 在信封层取不到，统一兜底
        wx.showToast({ title: '已执行', icon: 'success' });
        // 刷新效果复盘列表，让摊主立即看到执行结果
        self.loadAiHistory();
      }).catch(function () {
        wx.hideLoading();
        wx.showToast({ title: '执行没成功，请检查网络后重新点一次', icon: 'none' });
        app.logError('advisor/executeAiAction', '执行AI动作失败', { silent: true });
      });
    });
  },

  // ── 拒绝 AI 动作 ──────────────────────────
  rejectAiAction: function (e) {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子
    var self = this;
    var actionId = e.currentTarget.dataset.id;
    if (!actionId) return;

    // 二次确认：『忽略』是不可逆操作，紧邻『一键执行』，戴手套/手湿误触率高
    ui.danger({
      title: '确认忽略',
      content: '忽略后无法撤销，确定吗？',
      consequence: '该 AI 建议动作会被永久忽略并从待办列表移除，无法恢复。',
      confirmText: '忽略',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      app.request({
        url: '/ai-actions/' + actionId + '/execute',
        method: 'POST',
        data: { status: 'rejected' },
      }).then(function () {
        var remaining = self.data.aiActions.filter(function (a) { return a.id !== actionId; });
        self.setData({ aiActions: remaining });
        wx.showToast({ title: '已忽略', icon: 'none' });
      }).catch(function () {
        wx.showToast({ title: '忽略失败：请检查网络后重新点「忽略」，或下拉刷新建议列表', icon: 'none' });
      });
    });
  },

  // ── 流式口吻 ───────────────────────────────
  saysReply: function (text) {
    var self = this;
    this._clearSaysTimer();
    this._saysTimerId = streamText(text, function (display) {
      self.setData({ saysText: display });
    });
  },

  // ── 推送卡片点击 → 跳转对应页面 ─────────────
  handlePushTap: function (e) {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子
    var route = e.currentTarget.dataset.route;
    if (!route) return;
    var clean = String(route).replace(/^\/?pages\//, '').split('/')[0].split('?')[0];
    if (clean === 'index' || clean === 'voice' || clean === 'inventory' || clean === 'advisor' || clean === 'profile') {
      wx.switchTab({ url: '/pages/' + clean + '/' + clean });
    } else {
      var url = String(route).indexOf('/') === 0 ? route : '/pages/' + route + '/' + route;
      wx.navigateTo({ url: url });
    }
  },

  // ── 建议反馈 ───────────────────────────────
  onFeedback: function (e) {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子（「采纳/没帮上」按钮）
    var recId = e.currentTarget.dataset.id;
    var type = e.currentTarget.dataset.type;
    if (!recId) return;

    var fbMap = Object.assign({}, this.data.feedbackMap || {});
    fbMap[recId] = type;
    this.setData({ feedbackMap: fbMap });

    // 反馈到后端
    app.request({
      url: '/behavior/feedback',
      method: 'POST',
      data: {
        recommendation_id: recId,
        was_adopted: type === 'helpful',
      },
    }).catch(function (err) {
      // BUG-033：反馈上报是 fire-and-forget，失败不影响建议展示，留诊断日志。
      console.warn('[反馈] 上报失败', err);
    });
  },

  // ── 加入采购清单 ───────────────────────────
  addToPurchase: function () {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子
    var recIds = this.data.recommendationIds;

    if (!recIds || recIds.length === 0) { wx.showToast({ title: '暂无可用的建议', icon: 'none' }); return; }
    // N5：写操作加锁 + 在途提示，连点会重复 POST 生成/追加采购单
    if (this._addBusy) return;
    this._addBusy = true;
    var self = this;
    wx.showLoading({ title: '生成采购清单…' });

    app.request({ url: '/purchase/from-advice', method: 'POST', data: { recommendation_ids: recIds } })
      .then(function (res) {
        wx.hideLoading();
        self._addBusy = false;
        // 服务端已建/扩 draft 采购单（响应 data 只含 list_id/item_count/added_count/unmatched_items，
        // 不含 items）。早期版本试图读 res.items 构建 purchaseDraft 是永不执行的死代码，
        // 已移除——以服务端建单结果为准。
        ui.confirm({
          title: '采购清单已生成', content: '共' + res.item_count + '项建议。是否前往采购清单？',
          confirmText: '去查看', cancelText: '稍后',
        }).then(function (ok) { if (ok) wx.navigateTo({ url: '/pages/purchase/purchase' }); });
      }).catch(function (err) {
        wx.hideLoading();
        self._addBusy = false;
        var msg = (err && err.body && (err.body.detail || err.body.message)) || '加入采购清单失败，请重试';
        wx.showToast({ title: String(msg), icon: 'none' });
      });
  },

  // ── 跳转决策沙盘（试算统一在 sandbox 页） ───────────
  goSandbox: function () {
    this._maybeRequestPushConsent();  // P1-2：首个卡片交互的授权时机钩子
    wx.navigateTo({ url: '/pages/sandbox/sandbox' });
  },

  // ── 自由问数（机会 A，2026-10-24）：摊主用自己的话问，后端 LLM+摊位数据作答 ──
  onFreeQuestion: function (e) { this.setData({ freeQuestion: e.detail.value }); },

  // C / P2-5：t-chat-sender 的 send 事件 -> 复用原有 askFree（问答链路不变）
  onSenderSend: function (e) {
    var v = e && e.detail && e.detail.value;
    if (typeof v === 'string') this.setData({ freeQuestion: v.slice(0, 200) });
    this.askFree();
  },

  askFree: function () {
    var self = this;
    var q = (this.data.freeQuestion || '').trim();
    if (!q) { wx.showToast({ title: '先写下你的问题', icon: 'none' }); return; }
    if (this.data.askSubmitting) return;
    this.setData({ askSubmitting: true });
    app.request({ url: '/advisor/ask', method: 'POST', data: { question: q } })
      .then(function (d) {
        var a = (d && d.answer) || {};
        self.setData({
          askSubmitting: false,
          selectedQaIndex: -1,
          currentQa: {
            q: q, isFree: true, fallback: !!a.fallback,
            analysis: a.analysis || '这个问题军师一时答不上',
            strategy: a.strategy || '换个问法试试，或看看下面的快捷问题',
            benefit: a.benefit || '',
          },
        });
      })
      .catch(function () {
        self.setData({ askSubmitting: false });
        wx.showToast({ title: '提问失败，稍后再试', icon: 'none' });
      });
  },

  askPresetQa: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var item = this.data.qaPresets[idx];
    if (!item) return;
    if (!this.data.demoBuild) {
      // 非开发版：示例问题只当提问模板用，点一下就真问一次，不展示写死的答案
      this.setData({ freeQuestion: item.q, selectedQaIndex: -1 });
      this.askFree();
      return;
    }
    this.setData({
      selectedQaIndex: idx,
      currentQa: item
    });
    haptic.medium();
    // 预置卡是硬编码演示内容（demo:true），没有运行任何模型——如实说「示例
    // 问答」，不谎称「已完成研判分析」（去虚构口径，同 MOD-21/N7 F-06）
    wx.showToast({ title: '示例问答，试试输入你的问题', icon: 'none' });
  },

  // 修复（MOD-15）：三个快捷「一键」此前均为假实现却宣称已生效（无任何 API
  // 调用/storage 写入）。现改为如实引导——给出真实操作路径，不谎称已执行。
  executeQaAction: function (e) {
    var action = e.currentTarget.dataset.action;
    haptic.medium();
    if (action === 'purchase_adjust') {
      ui.confirm({
        title: '前往采购管理确认',
        content: '叶菜类采购调整需在采购管理中确认后才会写入清单。是否前往查看今日进货建议并采纳？',
        confirmText: '去采购',
      }).then(function (ok) {
        if (ok) wx.navigateTo({ url: '/pages/purchase/purchase' });
      });
    } else if (action === 'bundle_sale') {
      ui.confirm({
        title: '特惠连带建议',
        content: '连带销售方案为参考建议，需在「智能分析」页对定价建议一键改价后才生效。是否前往？',
        confirmText: '去定价',
      }).then(function (ok) {
        if (ok) wx.navigateTo({ url: '/pkg-insight/insight/insight' });
      });
    } else if (action === 'evening_clear') {
      ui.confirm({
        title: '晚市清货提醒',
        content: '阶梯折扣需在经营管理中对临期批次手动改价才会生效。是否前往查看临期批次？',
        confirmText: '去处理',
      }).then(function (ok) {
        // ops 不在 tabBar，switchTab 对非 tab 页必然 fail（同 handlePushTap 的 switchTab/navigateTo 区分）
        if (ok) wx.navigateTo({ url: '/pages/ops/ops?tab=clearance' });
      });
    }
  }
});
