/**
 * 语音记账页面 v3.2 — 页内纠错卡 / 多意图 / 草稿保护 / 上传进度 / 离线暂存
 *
 * v3.5 要点（X4：未建档词典商品的确认失败分类）：
 *   - 实测「进了2斤土豆」（商品在全局品类词典但本商户未建档）confirm 时后端先报
 *     「库存不足」而非「未找到商品」，上轮的「未找到商品→去添加」引导成死代码。
 *   - _confirmEvent 失败分类改为双条件：「未找到商品/请先在商品目录」→ 去添加建档；
 *     「库存不足」+ purchase/无方向 → 弹「“X”还没有进货记录」引导先记一笔进货
 *     （新增 _showPurchaseGuide）；其余错误维持现状。
 *
 * v3.3 要点（确认卡 / 纠错卡体验增强）：
 *   - 纠错卡新增「类型」四选一（进货/销售/损耗/支出），提交进 corrections.event_type，
 *     修正 ASR 把「卖」听成「买」、摊位费被记成进货这类方向错误。
 *   - 支出(expense)事件展示由 record-card 组件承接（「支/日常支出」，仅金额行）。
 *   - 词表外品名建议：product 为空但后端给了 product_word 候选词时，卡片下方出
 *     建议 chips，点击带出纠错卡走 correct→confirm 既有链路（confirm 只上报
 *     voice_log_id，本地直填后端不认，必须经 corrections.product 才算数）。
 *   - time_hint 时间语义提示条（如「昨天」→ 记入今天的说明）。
 *   - 复核 QA「多笔解析最后一张卡被底部导航遮挡需手动滚动」：解析后自动滚动到
 *     汇总条 + 结果区加大底部留白（.with-records），最后一张卡按钮不再贴 TabBar。
 *
 * v3.2 要点（低置信兜底路径体验重构）：
 *   - 串行原生纠错弹窗 → 页内纠错卡：商品 chips 点选（解析候选 +
 *     商户 SKU 缓存 + 打字兜底）、数量/金额 digit 数字键盘带单位、
 *     「重说这一项」单字段重录回填。correct 提交协议字段不变。
 *   - 多意图消费：后端 parse-text/upload 返回 events 数组（length>1）时
 *     渲染多张确认卡（逐条确认 + 一键全部确认）；events 缺失走旧单条路径。
 *   - SKU 名缓存：onShow 静默刷新（storage.getSkuNames/setSkuNames，TTL 10min）。
 *
 * v3.1 修复要点：
 *   - 录音改走 utils/recorder.js（顶层单次注册 onStop/onError），消除监听器叠加泄漏。
 *   - 上滑取消录音增加 _cancelledFlag 标志位，确保 onStop 回调丢弃已取消的录音。
 *   - 流式打印只做视觉，parseText 立即并行触发，避免打字停留期延迟入账。
 *   - confirmRecord 增加缺失字段防呆与 antiDuplicate 防双击。
 *   - 上传 fail 时 wx.saveFile 暂存录音文件，pending_retry 状态下可手动重传。
 *   - 上传改走 app.uploadFile 统一上传层：员工身份 401 退出员工身份并提示，不静默回退 owner token。
 *   - onHide 中停止进行中的录音，防止页面隐藏后静默上传。
 *   - 新增 onPullDownRefresh、chooseDialect、retryUpload 入口。
 */
var app = getApp();
var ui = require('../../utils/ui');
var streamText = require('../../utils/stream-text').streamText;
var storage = require('../../utils/storage');
var recorder = require('../../utils/recorder');
// 经营日报主动触达（PRD R2）：确认入库后的自然授权时机申请一次性订阅
var push = require('../../utils/push');
// 解析结果归一化纯逻辑（extractEvents / isUnrecognizableEvent / decideParsedState），
// 抽至 utils/voice-parse.js 以便 Node 单测；行为与页内实现一致。
var voiceParse = require('../../utils/voice-parse');
// 语音问经营（2026-11）：答案卡的语音播报（可选能力，插件未配置时优雅降级）
var tts = require('../../utils/tts');
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],

  data: {
    state: 'idle', mode: 'voice', skin: 'noon', micDenied: false,
    asrText: '', streamingText: '', textInput: '',
    parsed: null, todayCount: 0, recentLogs: [], greeting: '',
    waveBars: [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17],
    uploadProgress: 0,
    // 方言展示标签（点击切换）
    dialectLabel: '普通话',
    pendingUploadExists: false,
    debugMode: app.globalData && app.globalData.debugMode,
    // ── 多意图（v3.2）：events.length>1 时逐笔渲染 ──
    parsedEvents: null,        // 多意图事件数组（单条/旧后端为 null，走旧渲染）
    parseWarning: '',          // 后端 warning 字段（如部分内容没听清）
    confirmedCount: 0,         // 多意图已确认笔数
    showRecords: false,        // 确认卡是否可操作（独立于 state，重说录音时保持可点）
    // ── 纠错卡「类型」五选一（v3.4 增赊账/回款）：对应 corrections.event_type，与后端枚举严格一致 ──
    typeOptions: [
      { value: 'purchase', label: '进货' },
      { value: 'sale', label: '销售' },
      { value: 'waste', label: '损耗' },
      { value: 'expense', label: '支出' },
      { value: 'credit', label: '赊账/回款' },
    ],
    // ── 页内纠错卡（v3.2；v3.4 credit 类型补 party 客户名）──
    correction: null,          // {voice_log_id, record, product, quantity, unit, amount, event_type, party, candidates, submitting}
    // ── 竞赛演示高光快捷话术 ──
    demoPrompts: [
      { tag: '进货+赊账', label: '白菜进100斤80块，老王赊20块番茄', text: '白菜进了100斤花了80块，老王今天赊了20块番茄' },
      { tag: '销售+报损', label: '卖黄瓜15斤30块，菠菜碰烂损2斤', text: '卖了黄瓜15斤30块，上午菠菜碰烂报损2斤' },
      { tag: '还款对账', label: '老王微信还了上周欠的20块钱', text: '老王微信还了上周欠的20块钱' },
      { tag: '日常杂支', label: '付了今天摊位管理费垃圾费35块', text: '付了今天摊位管理费和垃圾费35块' },
      { tag: '早市进货', label: '大葱进50斤单价1块5，土豆30斤2块', text: '大葱进了50斤单价1块5，土豆30斤2块' }
    ],
    // ── 语音问经营（2026-11）：记账 / 问经营 双态 ──
    // 问经营模式仍调 /voice/parse-text，由后端意图分流（intent_hint）决定
    // 渲染军师卡还是记账确认卡——识别出明确记账话术时照常出卡，零行为改变。
    askMode: false,
    advisorAnswer: null,       // 问数结果卡 {question, analysis, strategy, benefit, fallback, route, routeLabel, isTab}
    ttsAvailable: false,       // 「播报」入口显隐（微信同声传译插件可用时才展示）
    askPrompts: [
      { tag: '销量', label: '今天卖了多少', text: '今天卖了多少' },
      { tag: '库存', label: '哪些菜快断货', text: '哪些菜快断货' },
      { tag: '临期', label: '临期批次怎么处理', text: '临期批次怎么处理' },
      { tag: '雨天', label: '下雨天叶菜怎么进货', text: '下雨天叶菜怎么进货' }
    ],
  },

  // 方言代码与展示名映射（与后端 asr_iflytek.py DIALECT_MAP 权威键严格一致）
  _dialectOptions: [
    { code: 'mandarin', name: '普通话' },
    { code: 'cantonese', name: '粤语' },
    { code: 'sichuan', name: '四川话' },
    { code: 'henan', name: '河南话' },
    { code: 'shandong', name: '山东话' },
  ],

  // 旧版设置页/历史存储值 → 权威 code（后端 DIALECT_MAP 同样保留这些兼容键）
  _dialectAliases: {
    sichuanese: 'sichuan',
    shanghainese: 'mandarin',
    southwest: 'mandarin',
  },

  onShow: function () {
    this.applySkin(app.resolveSkin());
    // 修复（MOD-63）：撤销入口（void_record）按权限显隐
    this.setData({ canVoid: !(app.hasPermission) || app.hasPermission('void_record') });
    this._syncDialectLabel();
    this.loadTodayCount();
    this._refreshSkuCacheIfNeeded();
    // 语音问经营：播报入口按插件可用性显隐（未配置「微信同声传译」时整体隐藏）
    this.setData({ ttsAvailable: tts.isAvailable() });
    // v5 重设计：顶栏时段问候（早市/午市/晚市收摊，摊主语言）
    var h = new Date().getHours();
    this.setData({
      greeting: h < 11 ? '早市开张，顺手记一笔' : h < 17 ? '午市间隙，说句话就记好' : '收摊了，把今天的账记完',
    });
  },

  onHide: function () {
    this._clearTypingTimer();
    // R1：采购清单提示弹窗计时器，切后台时取消，避免隐藏态弹窗
    if (this._purchaseHintTimer) { clearTimeout(this._purchaseHintTimer); this._purchaseHintTimer = null; }
    // 切后台/切 tab 时若仍在录音（含纠错卡「重说这一项」），立即停止并标记取消，
    // 避免 onStop 在隐藏态触发静默上传。
    if (this.data.state === 'listening' || this.data.state === 'respeaking') {
      this._cancelledFlag = true;
      try { recorder.stopRecording(); } catch (e) {}
      if (this.data.state === 'listening') this.setData({ state: 'idle' });
      else this._restoreAfterRespeak();
    }
  },

  onUnload: function () {
    // A1-04：与 onHide 对称，补取消流式打字 cancel 对象，避免卸载后残留 setData / 弹窗
    this._bumpParseSeq();
    this._clearTypingTimer();
    if (this._purchaseHintTimer) { clearTimeout(this._purchaseHintTimer); this._purchaseHintTimer = null; }
    require('../../utils/page-cleanup').cleanup(this);
  },

  onPullDownRefresh: function () {
    // P2 修复：去掉固定 500ms 等待——今日计数与最近记录都回来（或失败兜底）即停动画。
    this.loadTodayCount(function () { wx.stopPullDownRefresh(); });
  },

  _clearTypingTimer: function () {
    // streamText 返回 {cancel: function} 对象，必须调 .cancel()；
    // cancel() 内部会同时清理打字 interval 与停留 setTimeout。
    if (this._typingTimerId && typeof this._typingTimerId.cancel === 'function') {
      this._typingTimerId.cancel();
    }
    this._typingTimerId = null;
  },

  _syncDialectLabel: function () {
    var code = storage.getVoiceDialect();
    // 历史存储值（旧设置页的 sichuanese/shanghainese 等）先归一化再匹配
    var aliasCode = this._dialectAliases[code];
    if (aliasCode) code = aliasCode;
    var match = null;
    for (var i = 0; i < this._dialectOptions.length; i++) {
      if (this._dialectOptions[i].code === code) { match = this._dialectOptions[i]; break; }
    }
    this.setData({ dialectLabel: (match && match.name) || '普通话' });
  },

  chooseDialect: function () {
    var self = this;
    var current = storage.getVoiceDialect();
    var itemList = this._dialectOptions.map(function (it) {
      return it.code === current ? '✓ ' + it.name : it.name;
    });
    ui.choose({
      title: '选择方言',
      items: itemList.map(function (label) { return { label: label }; }),
    }).then(function (r) {
      if (!r) return;
      var picked = self._dialectOptions[r.index];
      if (picked && picked.code !== current) {
        storage.setVoiceDialect(picked.code);
        self.setData({ dialectLabel: picked.name });
        wx.showToast({ title: '已切换：' + picked.name, icon: 'none' });
      }
    });
  },

  // ── 模式切换 (草稿保护) ──────────────────
  // v3.2：切换时同步清掉多意图/纠错卡状态，避免确认卡跨模式残留。
  _bumpParseSeq: function () {
    this._parseSeq = (this._parseSeq || 0) + 1;
    return this._parseSeq;
  },
  _clearRecordState: function (extra) {
    this._bumpParseSeq();
    return Object.assign({
      state: 'idle', parsed: null, asrText: '', streamingText: '',
      parsedEvents: null, parseWarning: '', confirmedCount: 0,
      showRecords: false, correction: null, advisorAnswer: null,
    }, extra || {});
  },
  switchToVoice: function () {
    var self = this;
    if (this.data.textInput && this.data.textInput.trim()) {
      ui.confirm({
        title: '切换到语音', content: '文字输入的内容将会丢失，确定切换吗？',
      }).then(function (ok) {
        if (ok) { self._clearTypingTimer(); self.setData(self._clearRecordState({ mode: 'voice', textInput: '' })); }
      });
    } else {
      this._clearTypingTimer(); this.setData(this._clearRecordState({ mode: 'voice' }));
    }
  },
  switchToText: function () { this._clearTypingTimer(); this.setData(this._clearRecordState({ mode: 'text' })); },

  // ── 语音问经营：记账 / 问经营 双态切换（2026-11）──
  // 只切提示与话术，不改变请求链路：两种模式都调 /voice/parse-text，
  // 由后端 intent_hint 决定渲染军师卡还是记账确认卡（识别出明确记账
  // 话术时照常出卡，零行为改变）。
  switchToAskMode: function () {
    if (this.data.askMode) return;
    this._clearTypingTimer();
    this.setData(this._clearRecordState({ askMode: true }));
  },
  switchToLedgerMode: function () {
    if (!this.data.askMode) return;
    this._clearTypingTimer();
    this.setData(this._clearRecordState({ askMode: false }));
  },

  onTextInput: function (e) { this.setData({ textInput: e.detail.value }); },

  quickFillDemoText: function (e) {
    var text = e.currentTarget.dataset.text;
    if (!text) return;
    // 解析飞行期点击示例条：文本会填入输入框但 submitText 静默 return——
    // 用户会以为「点了没反应」，给明确反馈（demo 条不随 state 隐藏，保留可点性）
    if (this.data.state !== 'idle') {
      wx.showToast({ title: '正在解析上一条，稍候再试', icon: 'none' });
      return;
    }
    var haptic = require('../../utils/haptic');
    haptic.medium();
    this.setData({
      mode: 'text',
      textInput: text,
      correction: null,
      parsed: null,
      parsedEvents: null
    });
    this.submitText();
  },

  // 问经营模式快捷问题：点一下即提交问数（军师卡由 intent_hint 分支渲染）
  quickFillAskText: function (e) {
    var text = e.currentTarget.dataset.text;
    if (!text) return;
    // 同 quickFillDemoText：飞行期点击给明确反馈，避免「点了没反应」
    if (this.data.state !== 'idle') {
      wx.showToast({ title: '正在解析上一条，稍候再试', icon: 'none' });
      return;
    }
    var haptic = require('../../utils/haptic');
    haptic.medium();
    this.setData({
      mode: 'text',
      textInput: text,
      correction: null,
      parsed: null,
      parsedEvents: null,
      advisorAnswer: null
    });
    this.submitText();
  },

  submitText: function () {
    var text = this.data.textInput.trim();
    if (!text) { wx.showToast({ title: '请输入内容', icon: 'none' }); return; }
    // 修复（MOD-60）：解析请求飞行期无守卫，连点两次 → 两次 POST /voice/parse-text
    // 各落一条 VoiceLog（重复待确认记录，confirm 还可能双计入账）——与语音路径
    // state!=='idle' 守卫对齐
    if (this.data.state !== 'idle') return;
    this.setData({ state: 'processing', asrText: text });
    // 修复：立即发起 parseText（与语音路径对齐），streamReply 仅做视觉，避免打字停留 2.6s 延迟入账。
    this.parseText(text);
    this.streamReply(text);
  },

  // ── 流式字幕（逐字打印）────────────────────
  streamReply: function (text, done) {
    var self = this;
    this._clearTypingTimer();
    this._typingTimerId = streamText(text, function (display) {
      self.setData({ streamingText: display });
    }, done);
  },

  // ── 语音录制 (由 voice-button 组件触发) ─────────
  onStart: function () {
    if (this.data.state !== 'idle' || this.data.mode !== 'voice') return;
    try { require('../../utils/haptic').medium(); } catch (e) {}
    this.setData({ state: 'listening', micDenied: false });
    var self = this;
    // 修复：每次按下都重置取消标志；录音 API 走 utils/recorder.js（顶层单次注册），
    // 不再在本页累积 wx.getRecorderManager().onStop/onError 监听器。
    this._cancelledFlag = false;
    recorder.startRecording().then(function (res) {
      // 已被 onCancel/onHide 标记取消的录音丢弃结果，避免"取消后仍入账"。
      if (self._cancelledFlag) return;
      self.setData({ state: 'uploading' });
      self.handleRecordingResult(res);
    }).catch(function (err) {
      console.error('Record error:', err);
      if (!self._cancelledFlag) {
        // 权限拒绝与「没听清」是两种问题：前者重试多少次都没用，需引导去设置页开麦克风
        var msg = String((err && (err.errMsg || err.message)) || '');
        self.setData({ state: 'error', micDenied: /auth|permission|authorize/i.test(msg) });
      }
    });
  },
  onEnd: function () {
    if (this.data.state === 'listening') {
      try { require('../../utils/haptic').light(); } catch (e) {}
      recorder.stopRecording();
    }
  },
  onCancel: function () {
    if (this.data.state !== 'listening') return;
    // 修复：先置取消标志再 stop，确保 onStop 回调见到 _cancelledFlag=true 走丢弃分支。
    this._bumpParseSeq();
    this._cancelledFlag = true;
    try { recorder.stopRecording(); } catch (e) {}
    this.setData({ state: 'idle' });
    wx.showToast({ title: '已取消', icon: 'none' });
  },

  // ── 处理录音结果 ─────────────────────────────
  handleRecordingResult: function (res) {
    var filePath = res && res.tempFilePath;
    if (!filePath) { this.setData({ state: 'error' }); return; }
    this._uploadRecording(filePath);
  },

  // 上传录音文件；uploadPath 可重用，便于失败后从暂存路径重传。
  // H1b：改走 app.uploadFile 统一上传层——不再硬取 owner accessToken，
  // 员工身份 401 由 app 层退出员工身份并提示，杜绝身份静默回退 owner；
  // 无员工身份的 401 由 app 层 ensureLogin 换 token 自动重试一次；
  // 上传进度经 onProgressUpdate 回调透传。
  _uploadRecording: function (filePath) {
    var self = this;
    var seq = this._bumpParseSeq();
    this.setData({ uploadProgress: 0 });

    app.uploadFile({
      url: '/voice/upload',
      filePath: filePath,
      name: 'audio',
      formData: { dialect: storage.getVoiceDialect() },
      onProgressUpdate: function (res) {
        if (self._parseSeq !== seq) return;
        self.setData({ uploadProgress: res.progress });
      },
    }).then(function (data) {
      if (self._parseSeq !== seq || self._cancelledFlag) return;
      if (!data) { self.setData({ state: 'error' }); return; }
      var asrText = (data.asr_text || '').trim();
      var parsed = data.parsed;
      var hasEvents = Array.isArray(data.events) && data.events.length > 0;
      if (asrText) {
        self.setData({ asrText: asrText, uploadProgress: 100 });
        // 语音问经营：后端已把这句话分流为问数并直答（不落记账流），
        // 不再发起 parseText（避免重复问数）。
        if (data.intent_hint === 'question') {
          self.streamReply(asrText);
          self._applyAdvisor(data);
          return;
        }
        if ((parsed && parsed.voice_log_id) || hasEvents) {
          // v3.2：统一走 _applyParsed（多意图 events / 单条 parsed 兼容），
          // 单条时状态判定与旧版一致（conf>=0.8 直确认）。
          self._applyParsed(data);
        } else {
          // 修复：fallback 路径立即发起 parseText，streamReply 仅做视觉。
          // 删除原 _parseResult 守卫（其从未被赋值，恒真会导致双重 parseText 落两条 VoiceLog）。
          self.streamReply(asrText);
          self.parseText(asrText);
        }
      } else {
        self._clearTypingTimer();
        self.setData(self._clearRecordState({ mode: 'text', uploadProgress: 0 }));
        wx.showToast({ title: '语音识别未成功，请使用文字输入', icon: 'none', duration: 2500 });
      }
    }).catch(function (err) {
      if (self._parseSeq !== seq || self._cancelledFlag) return;
      // 员工身份过期：app 层已退出员工身份并 toast，这里只回到错误态，避免误导性的「网络异常」文案
      if (err && err.type === 'staff_auth_expired') { self.setData({ state: 'error' }); return; }
      // 网络失败：wx.saveFile 持久化临时音频文件，避免断网即丢；提供重传入口。
      if (!err || err.type === 'network_error') {
        wx.saveFile({
          tempFilePath: filePath,
          success: function (saveRes) {
            self._pendingUploadPath = saveRes.savedFilePath;
            self.setData({ state: 'pending_retry', pendingUploadExists: true });
            wx.showToast({ title: '网络异常，已暂存录音，可点重新上传', icon: 'none', duration: 2500 });
          },
          fail: function () {
            self.setData({ state: 'error' });
            wx.showToast({ title: '上传失败，请重试', icon: 'none' });
          },
        });
        return;
      }
      // 业务/服务端错误：直接提示，不暂存
      self.setData({ state: 'error' });
      wx.showToast({ title: (err.body && err.body.detail) || '上传失败，请重试', icon: 'none' });
    });
  },

  // 错误面板"重试"按钮：从暂存路径重新上传（若有），否则回到 idle 让摊主重录。
  retryUpload: function () {
    if (this._pendingUploadPath) {
      var filePath = this._pendingUploadPath;
      this._pendingUploadPath = null;
      this.setData({ state: 'uploading', pendingUploadExists: false, uploadProgress: 0 });
      this._uploadRecording(filePath);
    } else {
      this.resetToIdle();
    }
  },

  // ── 文本解析 (核心) ──────────────────────────
  parseText: function (text) {
    var self = this;
    var seq = this._bumpParseSeq();
    return app.request({ url: '/voice/parse-text', method: 'POST', data: { text: text } })
      .then(function (res) {
        if (self._parseSeq !== seq) return;
        // 语音问经营：后端意图分流为问数时渲染军师卡（answer 自带降级话术），
        // 否则走原记账卡渲染（零行为改变）。
        if (res && res.intent_hint === 'question') { self._applyAdvisor(res); return; }
        // v3.2：兼容多意图契约（events 数组 + warning），单条时状态与旧版一致（'success'）。
        self._applyParsed(res, 'success');
      }).catch(function () {
        if (self._parseSeq !== seq) return;
        self.setData({ state: 'error' });
      });
  },

  // ── 语音问经营：军师答案卡（复用参谋页卡片结构，样式随本页 wxss）──
  _applyAdvisor: function (res) {
    var a = (res && res.advisor && res.advisor.answer) || {};
    var question = (res && res.advisor && res.advisor.question) || this.data.asrText || '';
    var route = this._guessAskRoute(question);
    this.setData({
      state: 'success',
      parsed: null,
      parsedEvents: null,
      parseWarning: '',
      showRecords: false,
      confirmedCount: 0,
      advisorAnswer: {
        question: question,
        fallback: !!a.fallback,
        analysis: a.analysis || '这个问题军师一时答不上',
        strategy: a.strategy || '换个问法试试，或看看上面的快捷问题',
        benefit: a.benefit || '',
        route: route ? route.route : '',
        routeLabel: route ? route.label : '',
        isTab: route ? !!route.isTab : false,
      },
    });
    this.loadTodayCount();
    wx.nextTick(function () {
      wx.pageScrollTo({ selector: '.advisor-inline', duration: 250 });
    });
  },

  // 答案关键词 → 「去处理」落地页（库存/赊账对账/采购）。命中才给按钮，
  // 未命中时摊主可直接回参谋页细看或再问一句。
  _guessAskRoute: function (question) {
    var q = String(question || '');
    var rules = [
      { keys: ['断货', '缺货', '库存', '临期', '损耗', '报损', '保质', '过期'], route: '/pages/inventory/inventory', label: '去处理库存', isTab: true },
      { keys: ['对账', '欠款', '赊账', '催', '还钱', '回款', '账龄'], route: '/pages/credit/credit', label: '去处理欠款', isTab: false },
      { keys: ['进货', '采购', '备货', '补货'], route: '/pages/purchase/purchase', label: '去处理采购', isTab: false },
    ];
    for (var i = 0; i < rules.length; i++) {
      for (var j = 0; j < rules[i].keys.length; j++) {
        if (q.indexOf(rules[i].keys[j]) >= 0) return rules[i];
      }
    }
    return null;
  },

  // 答案卡「去处理」：tabBar 页（库存）用 switchTab，其余页面 navigateTo
  // （同 advisor 页 handlePushTap 的跳转区分）。
  goAskRoute: function () {
    var a = this.data.advisorAnswer;
    if (!a || !a.route) return;
    try { require('../../utils/haptic').medium(); } catch (e) {}
    if (a.isTab) {
      wx.switchTab({ url: a.route });
    } else {
      wx.navigateTo({ url: a.route });
    }
  },

  // 答案卡「播报」：微信同声传译插件做 TTS（按钮仅插件可用时展示）。
  // 播报内容取「研判+策略+效益」，插件单次上限 150 字由 tts.speak 截断。
  speakAnswer: function () {
    var a = this.data.advisorAnswer;
    if (!a) return;
    try { require('../../utils/haptic').light(); } catch (e) {}
    var speech = '研判：' + (a.analysis || '') + '。策略：' + (a.strategy || '') +
      '。' + (a.benefit || '');
    tts.speak(speech).catch(function () {
      wx.showToast({ title: '播报没成功，稍后再试', icon: 'none' });
    });
  },

  // ── 解析结果落到页面（归一化纯逻辑在 utils/voice-parse.js，可单测）──
  // 单条走旧 state 判定，多条按整体置信度；具体口径见 voice-parse.decideParsedState。
  _applyParsed: function (data, defaultState) {
    var result = voiceParse.decideParsedState(data, defaultState);
    var events = result.events;
    if (events.length === 0) { this.setData({ state: 'error' }); return; }
    this.setData({
      parsed: events[0],
      parsedEvents: events.length > 1 ? events : null,
      parseWarning: result.warning,
      confirmedCount: 0,
      showRecords: true,
      state: result.state,
    });
    this.loadTodayCount();
    // 复核修复（QA：多笔解析时最后一张卡的确认按钮被底部导航遮挡需手动滚动）：
    // 解析完自动滚到汇总条，让第一张确认卡进入视口，摊主不再以为「点了没反应」；
    // 配合 .with-records 加大的页面底部留白，滚到底后最后一张卡的按钮区域
    // 在 375×667 / 320×568 都不会被 TabBar 贴边遮挡。
    if (events.length > 1) {
      wx.nextTick(function () {
        wx.pageScrollTo({ selector: '.multi-bar', duration: 250 });
      });
    }
  },

  // ── 订阅消息自然授权时机①（PRD R2）：语音记账确认入库后申请一次 ──
  // 前置（本地 declined / 后端开关）与结果上报都封装在 utils/push 里；
  // try-catch + catch 双保险静默：授权链路任何异常都不影响记账主流程。
  _askPushConsent: function () {
    try {
      push.requestPushConsent().catch(function () { /* 静默 */ });
    } catch (e) { /* 静默 */ }
  },

  // ── 确认入账（单条 / 多意图逐条共用）────────────────
  confirmRecord: function (e) {
    // record-card 回传 {record}；多意图时据此定位对应一笔，单条时兜底 this.data.parsed。
    var record = (e && e.detail && e.detail.record) || this.data.parsed;
    if (!record || !record.voice_log_id) return;
    // 缺字段防呆路径以 reject 收尾（引导/提示已在 _confirmEvent 内展示），
    // bindtap 直返的 promise 必须自行 catch，否则成「未处理 Promise 拒绝」噪音。
    return this._confirmEvent(record).catch(function () {});
  },

  // ── 未建档商品引导（P2）：confirm / correct 失败 detail 含「未找到商品…」时，
  // 从引号内解析商品名（后端文案为「未找到商品“青椒”，请先在商品目录添加…」），
  // 弹「去添加」modal 直达商品目录。页内不再重复 toast（app 层已 toast 后端 detail），
  // 同一失败路径只出其一；确认链路（_confirmEvent）与纠错卡保存（submitCorrection）共用本方法。
  _showCatalogGuide: function (detail) {
    var m = /[“"「]([^”"」]+)[”"」]/.exec(typeof detail === 'string' ? detail : '');
    var name = m && m[1] ? m[1].trim() : '';
    // 后端兜底名「未知商品」没有引导价值，退回通用文案
    if (name === '未知商品') name = '';
    ui.confirm({
      title: name ? '未找到商品“' + name + '”' : '这个商品还没建档',
      content: name
        ? '是否现在去商品目录建档？添加一次（名字+单位即可），以后语音就能直接认出它。'
        : '去商品目录添加一次（名字+单位即可），以后语音就能直接认出它。现在去添加吗？',
      confirmText: '去添加',
    }).then(function (ok) {
      if (!ok) return;
      if (!app.hasPermission('inventory_adjust')) {
        wx.showToast({ title: '当前身份无商品管理权限，请让老板建档', icon: 'none' });
        return;
      }
      wx.navigateTo({ url: '/pages/catalog/catalog' });
    });
    // 取消：安静返回，卡片与解析结果保持原状，摊主可改后再试
  },

  // ── 「还没进货」引导（X4）──────────────────────
  // 触发条件：confirm 失败 detail 含「库存不足」，且解析记录 event_type 为
  // purchase / 无方向。判定依据：未建档词典商品（如「进了2斤土豆」，土豆在全局
  // 品类词典但本商户未建档）confirm 时后端先走存量校验报「库存不足」，不会报
  // 「未找到商品」，因此这类场景引导先记一笔进货——既补库存也顺带完成首次建档。
  // 本地无“已购品类”缓存可查（storage 仅有商户目录名 skuNames），按
  // purchase + 库存不足 简化判定，不额外发请求探测。页内不重复 toast（app 层已
  // toast 后端 detail），同一失败只出「引导 modal」一个交互。
  _showPurchaseGuide: function (record, detail) {
    // 品名优先取解析结果，缺失时从 detail 引号内兜底解析（与 _showCatalogGuide 同规则）
    var name = String((record && (record.product || record.product_word)) || '').trim();
    if (!name) {
      var m = /[“"「]([^”"」]+)[”"」]/.exec(typeof detail === 'string' ? detail : '');
      name = (m && m[1] ? m[1] : '').trim();
    }
    if (name === '未知商品') name = '';
    var self = this;
    ui.confirm({
      title: name ? '“' + name + '”还没有进货记录' : '这个商品还没有进货记录',
      content: name
        ? '先记一笔进货（如「进了' + name + '20斤40块」），库存有了才能卖，账才对得上。现在记一笔吗？'
        : '先记一笔进货（如「进了土豆20斤40块」），库存有了才能卖，账才对得上。现在记一笔吗？',
      confirmText: '去记进货',
    }).then(function (ok) {
      if (!ok) return;
      // 保持当前语音页（voice 本身是 tab 页，等价于 switchTab 回
      // /pages/voice/voice 的“保持当前页”路径）：切到文字输入并预填「进了+品名」，
      // 摊主补上数量/金额即可入第一笔进货。
      self.setData({ mode: 'text', correction: null, parsed: null, parsedEvents: null });
      var ta = { detail: { value: '进了' + name } };
      try { self.onTextInput(ta); } catch (e) {}
    });
    // 取消：安静返回，卡片与解析结果保持原状，可换说法重试或去纠错卡修改
  },

  // ── 语音进货与采购清单联动 ──────────────────────────
  // 修复（MOD-14）：原实现只按名称匹配后弹 toast「已核销采购清单」，实际
  // PurchaseItem.status 原地不动（真核销只发生在验收确认/confirm-order 链路），
  // 摊主以为核销了、下次进采购页条目仍是待采购。现改为如实提示 + 引导去采购页确认。
  _autoReconcilePurchase: function (record) {
    if (!record || record.event_type !== 'purchase') return;
    var self = this;
    var productName = String(record.product || record.product_word || '').trim();
    if (!productName) return;
    var qty = Number(record.quantity || 0);
    app.request({ url: '/purchase/today' }).then(function (res) {
      var list = res && (res.data || res);
      if (!list || !list.items || !list.items.length) return;
      var match = list.items.find(function (it) {
        if (it.status === 'purchased' || it.status === 'cancelled') return false;
        var pName = (it.product_name || '').trim();
        return pName === productName || pName.indexOf(productName) >= 0 || productName.indexOf(pName) >= 0;
      });
      if (match) {
        if (self._purchaseHintTimer) clearTimeout(self._purchaseHintTimer);
        self._purchaseHintTimer = setTimeout(function () {
          self._purchaseHintTimer = null;
          ui.confirm({
            title: '采购清单有待核销项',
            content: '语音进货已入账。采购清单里还有待采购项「' + match.product_name + '」' +
              (Number(match.recommended_qty) || '') + '，去采购管理确认验收后才会核销。',
            confirmText: '去核销',
            cancelText: '知道了',
          }).then(function (ok) {
            if (ok) wx.navigateTo({ url: '/pages/purchase/purchase' });
          });
        }, 1500);
      }
    }).catch(function () {});
  },

  _confirmEvent: function (record, opts) {
    opts = opts || {};
    // 修复：缺失必填字段不允许确认，避免后端落一条数量为 0 的脏账。
    var missing = record.missing_fields || [];
    if (missing.length > 0) {
      // X4 补口：缺的是「商品」本身（说了个词典里没有的词，解析不出品名）时，
      // 「请先补充缺失字段」对摊主没有可操作性——直接给「去添加」建档引导。
      if (missing.indexOf('product') >= 0 && record.product_word) {
        this._showCatalogGuide('未找到商品“' + record.product_word + '”，请先在商品目录添加该商品或品类');
        return Promise.reject(new Error('missing_product'));
      }
      wx.showToast({ title: '请先补充缺失字段后再确认', icon: 'none' });
      return Promise.reject(new Error('missing_fields'));
    }
    var self = this;
    // 修复：antiDuplicate 防止快速双击产生两个并发 confirm 请求越过后端幂等检查。
    return app.request({
      url: '/voice/confirm',
      method: 'POST',
      data: { voice_log_id: record.voice_log_id },
      antiDuplicate: true,
      dupKey: 'voice:confirm:' + record.voice_log_id,
    }).then(function () {
      if (self.data.parsedEvents && self.data.parsedEvents.length > 1) {
        // 多意图：标记这一笔已入账，全部完成才收起页面。
        var events = self.data.parsedEvents.map(function (ev) {
          return ev.voice_log_id === record.voice_log_id
            ? Object.assign({}, ev, { _confirmed: true })
            : ev;
        });
        var done = events.filter(function (ev) { return ev._confirmed; }).length;
        self.setData({ parsedEvents: events, confirmedCount: done });
        self.loadTodayCount();
        if (record && record.event_type === 'purchase') {
          self._autoReconcilePurchase(record);
        }
        if (done >= events.length) {
          wx.showToast({ title: events.length + ' 笔都记好了', icon: 'success' });
          self.resetToIdle();
          self._askPushConsent();
        } else if (!opts.silent) {
          wx.showToast({ title: '已记 ' + done + '/' + events.length + ' 笔', icon: 'success' });
        }
      } else {
        wx.showToast({ title: '记账成功', icon: 'success' });
        // 修复：单条确认后同步刷新「今日已记 N」与最近记录列表，
        // 否则摊主看到 toast 但列表仍是旧数据，以为没点上。
        self.loadTodayCount();
        if (record && record.event_type === 'purchase') {
          self._autoReconcilePurchase(record);
        }
        self.resetToIdle();
        self._askPushConsent();
      }
    }).catch(function (err) {
      // 修复：app.request 已在层弹后端 detail（如商品未在品类表中找到），此处不再覆盖 toast，
      // 让摊主看到真正失败原因。
      // X4 错误分类改为双条件（其余错误维持现状，只吃 app 层 toast）：
      // ① detail 含「未找到商品 / 请先在商品目录」→ 品名不在后端词典 → 既有「去添加」建档引导；
      // ② detail 含「库存不足」→ 实测「进了2斤土豆」（土豆在全局品类词典但本商户未建档）时，
      //    confirm 先走存量校验报「库存不足」而非「未找到商品」，仅靠 ① 会让「去添加」成死代码。
      //    其中 purchase / 无方向 事件 → 弹「“X”还没有进货记录」引导先记一笔进货
      //    （storage 只有商户目录名缓存、无“已购品类”缓存，按 purchase+库存不足 简化判定，
      //    不做文案关键词以外的过度设计）；
      //    sale 等显式方向 → 维持既有「去记进货」文案（现状不变）。
      var detail = err && err.body && (err.body.detail || err.body.message);
      detail = typeof detail === 'string' ? detail : '';
      if (detail.indexOf('未找到商品') >= 0 || detail.indexOf('请先在商品目录') >= 0) {
        // ① 品名完全不在词典：解析商品名弹「去添加」引导，直达商品目录建档
        self._showCatalogGuide(detail);
      } else if (detail.indexOf('库存不足') >= 0) {
        var eventType = record.event_type || '';
        if (eventType === 'purchase' || eventType === '') {
          // ② purchase/无方向 + 库存不足：引导先记一笔进货（顺带完成首次建档）
          self._showPurchaseGuide(record, detail);
        } else {
          // ③ 显式 sale 等方向 + 库存不足：维持既有「去记进货」文案
          ui.confirm({
            title: '还没记过这笔货的进货',
            content: '先记一笔进货（例如「进了土豆20斤40块」），库存有了再卖，账才对得上。现在切换到文字输入吗？',
            confirmText: '去记进货',
          }).then(function (ok) {
            if (!ok) return;
            self.setData({ mode: 'text', correction: null, parsed: null, parsedEvents: null });
            var ta = { detail: { value: '进了' } };
            try { self.onTextInput(ta); } catch (e) {}
          });
        }
      }
      // 一键全部确认（silent）时失败即停：把错误抛回串行链，剩余笔留给逐条处理。
      if (opts.silent) throw err;
    });
  },

  // 多意图：一键全部确认（串行提交，失败即停在出错的那笔）。
  confirmAll: function () {
    var self = this;
    var pending = (this.data.parsedEvents || []).filter(function (ev) { return !ev._confirmed; });
    if (pending.length === 0 || this._confirmAllRunning) return;
    this._confirmAllRunning = true;
    var run = pending.reduce(function (chain, ev) {
      return chain.then(function () { return self._confirmEvent(ev, { silent: true }); });
    }, Promise.resolve());
    var settle = function () { self._confirmAllRunning = false; };
    run.then(settle, settle);
  },

  // ── 页内纠错卡（v3.2，替代串行 showModal；v3.3 增加类型四选一）────────────
  // 提交协议：POST /voice/correct
  //   { voice_log_id, corrections: { product?, quantity?, total_amount?, event_type? } }
  // （total_amount / event_type 属后端 VoiceCorrection 白名单字段。）
  correctAndConfirm: function (e) {
    var record = (e && e.detail && e.detail.record) || this.data.parsed;
    if (!record || !record.voice_log_id) return;
    this.openCorrection(record);
  },

  openCorrection: function (record) {
    this._stateBeforeRespeak = this.data.state;
    // 类型默认取解析值；旧后端若给了未知枚举则不预选，避免「没动类型也悄悄改类型」
    // （submitCorrection 只在与解析值不同时才提交 corrections.event_type）。
    var knownTypes = ['purchase', 'sale', 'waste', 'expense', 'credit'];
    this.setData({
      correction: {
        voice_log_id: record.voice_log_id,
        record: record,
        product: record.product || '',
        quantity: record.quantity != null ? String(record.quantity) : '',
        unit: record.unit || '斤',
        amount: record.total_amount != null ? String(record.total_amount) : '',
        event_type: knownTypes.indexOf(record.event_type) >= 0 ? record.event_type : '',
        party: record.party_name || '',
        candidates: this._buildProductCandidates(record),
        submitting: false,
      },
    });
    // UI 修复：纠错卡渲染在页面底部，不滚动定位会被 TabBar 挡住，用户以为点了没反应。
    wx.nextTick(function () {
      wx.pageScrollTo({ selector: '.cp', duration: 250 });
    });
  },

  // 商品候选：本次解析商品名 + 后端解析候选（如有）+ 商户 SKU 缓存，去重取前 10。
  _buildProductCandidates: function (record) {
    var seen = {};
    var list = [];
    function add(name) {
      name = (name || '').trim();
      if (name && !seen[name]) { seen[name] = true; list.push(name); }
    }
    if (record && record.product) add(record.product);
    // 词表外品名候选（v3.3）：product 为空时后端给的剥离数量词后的品名（product_word），
    // 是纠错时唯一的品名线索，放进 chips 让摊主一键选中。
    if (record && record.product_word) add(record.product_word);
    var parsedCands = (record && (record.candidates || record.product_candidates)) || [];
    for (var i = 0; i < parsedCands.length; i++) {
      add(typeof parsedCands[i] === 'string' ? parsedCands[i] : parsedCands[i] && parsedCands[i].name);
    }
    var skuNames = storage.getSkuNames();
    for (var j = 0; j < skuNames.length; j++) add(skuNames[j]);
    return list.slice(0, 10);
  },

  // SKU 名缓存：过期时后台静默刷新，失败不打扰（旧缓存仍可用）。
  // /catalog/skus 已启用分页（默认 20/页），全量缓存改走 app.fetchAllSkus 循环拉取。
  _refreshSkuCacheIfNeeded: function () {
    if (!storage.isSkuCacheStale()) return;
    app.fetchAllSkus().then(function (skus) {
      var names = (skus || []).map(function (s) { return s && s.name; });
      storage.setSkuNames(names);
    }).catch(function () { /* 静默：纠错 chips 还有解析商品名兜底 */ });
  },

  closeCorrection: function () {
    if (this.data.state === 'respeaking' || (this.data.state === 'uploading' && this.data.correction)) {
      this._cancelledFlag = true;
      this._bumpParseSeq();
      if (this.data.state === 'respeaking') {
        try { recorder.stopRecording(); } catch (e) {}
      }
      this._restoreAfterRespeak();
    }
    this.setData({ correction: null });
  },

  pickProductChip: function (e) {
    var name = e.currentTarget.dataset.name;
    if (!name) return;
    this.setData({ correction: Object.assign({}, this.data.correction, { product: name }) });
  },
  onCorrectProduct: function (e) {
    this.setData({ correction: Object.assign({}, this.data.correction, { product: e.detail.value }) });
  },
  // 赊账/回款（v3.4）：客户名输入 —— credit 事件 confirm 必填
  onCorrectParty: function (e) {
    this.setData({ correction: Object.assign({}, this.data.correction, { party: e.detail.value }) });
  },
  onPopupVisibleChange: function (e) {
    if (e && e.detail && !e.detail.visible) {
      this.closeCorrection();
    }
  },
  onStepperQuantityChange: function (e) {
    var val = e && e.detail && e.detail.value;
    if (this.data.correction) {
      this.setData({ correction: Object.assign({}, this.data.correction, { quantity: String(val != null ? val : '') }) });
    }
  },
  onCorrectQuantity: function (e) {
    var val = e && e.detail ? (e.detail.value != null ? e.detail.value : e.detail) : '';
    this.setData({ correction: Object.assign({}, this.data.correction, { quantity: val }) });
  },
  onCorrectAmount: function (e) {
    this.setData({ correction: Object.assign({}, this.data.correction, { amount: e.detail.value }) });
  },

  // ── 类型/方向切换（v3.3）：纠错卡四选一 chips（进货/销售/损耗/支出）──
  // 数据流：点击 → correction.event_type → submitCorrection 里与解析值比对，
  // 不同才写入 corrections.event_type → POST /voice/correct → 后端改方向后 confirm。
  pickTypeChip: function (e) {
    var value = e.currentTarget.dataset.value;
    if (!value || !this.data.correction) return;
    this.setData({ correction: Object.assign({}, this.data.correction, { event_type: value }) });
  },

  // ── 词表外品名建议（v3.3）：点击候选词即填为商品，并带出纠错卡 ──
  // 不做本地直填后直接确认：confirm 只上报 voice_log_id，后端不认识本地填的词会
  // 直接失败（未找到商品/缺字段）。必须走纠错卡「保存并确认」→ corrections.product
  // 提交给后端，之后 _confirmEvent 的确认链路（含「去添加」建档引导）才走得通。
  pickSuggestedProduct: function (e) {
    var ds = (e && e.currentTarget && e.currentTarget.dataset) || {};
    if (!ds.name) return;
    this.openCorrection(Object.assign({}, ds.record || this.data.parsed || {}, { product: ds.name }));
  },

  // ── 重说这一项：只重录纠错卡这一笔，识别结果自动回填 ──
  toggleRespeak: function () {
    var self = this;
    if (this.data.state === 'respeaking') {
      try { recorder.stopRecording(); } catch (e) {}
      return;
    }
    if (!this.data.correction) return;
    if (this.data.state !== 'success' && this.data.state !== 'confirm_needed') return;
    var respeakSeq = this._bumpParseSeq();
    this._cancelledFlag = false;
    this._stateBeforeRespeak = this.data.state;
    this.setData({ state: 'respeaking' });
    recorder.startRecording().then(function (res) {
      if (self._cancelledFlag || self._parseSeq !== respeakSeq) {
        if (self._parseSeq === respeakSeq) self._restoreAfterRespeak();
        return;
      }
      self.setData({ state: 'uploading', uploadProgress: 0 });
      self._uploadRespeak(res && res.tempFilePath);
    }).catch(function () {
      if (self._parseSeq !== respeakSeq) return;
      if (!self._cancelledFlag) wx.showToast({ title: '没录上，再试一次', icon: 'none' });
      self._restoreAfterRespeak();
    });
  },

  _restoreAfterRespeak: function () {
    this.setData({ state: this._stateBeforeRespeak || 'confirm_needed' });
  },

  _uploadRespeak: function (filePath) {
    var self = this;
    if (!filePath) { this._restoreAfterRespeak(); return; }
    var seq = this._bumpParseSeq();
    var targetLogId = this.data.correction && this.data.correction.voice_log_id;
    app.uploadFile({
      url: '/voice/upload',
      filePath: filePath,
      name: 'audio',
      formData: { dialect: storage.getVoiceDialect() },
      onProgressUpdate: function (res) {
        if (self._parseSeq !== seq || self._cancelledFlag) return;
        self.setData({ uploadProgress: res.progress });
      },
    }).then(function (data) {
      if (self._parseSeq !== seq || self._cancelledFlag) return;
      self._restoreAfterRespeak();
      if (!self.data.correction || (targetLogId && self.data.correction.voice_log_id !== targetLogId)) return;  // 卡片已被收起或切换，丢弃本次回填
      var parsed = data && data.parsed;
      var asrText = (data && data.asr_text) || '';
      var patch = {};
      if (parsed && parsed.product) patch.product = parsed.product;
      if (parsed && parsed.quantity != null) patch.quantity = String(parsed.quantity);
      // 短句且不含数字 → 大概率是把商品名重说了一遍，直接当商品名回填。
      if (!patch.product && !patch.quantity && asrText && asrText.length <= 6 && !/[0-9.]/.test(asrText)) {
        patch.product = asrText.trim();
      }
      if (!Object.keys(patch).length) {
        wx.showToast({ title: '没听清这一项，请手动改或再试', icon: 'none' });
        return;
      }
      self.setData({ correction: Object.assign({}, self.data.correction, patch) });
      wx.showToast({ title: '已填入，请核对', icon: 'none' });
    }).catch(function () {
      if (self._parseSeq !== seq || self._cancelledFlag) return;
      self._restoreAfterRespeak();
      // app 层已 toast（网络/服务端），纠错卡保留已填内容继续手动改。
    });
  },

  // 保存纠错并立即确认（协议与旧版一致，v3.3 起支持类型纠错）。
  // POST /voice/correct
  //   { voice_log_id, corrections: { product?, quantity?, total_amount?, event_type? } }
  // （total_amount / event_type 均属后端 VoiceCorrection 白名单字段，金额 0~1000000。）
  submitCorrection: function () {
    var c = this.data.correction;
    if (!c || c.submitting) return;
    var record = c.record || {};
    var missing = record.missing_fields || [];

    var product = (c.product || '').trim();
    // P1-1 修复：手动把缺商品的记录切成「赊账/回款」后，商品/数量输入框已隐藏、
    // c.product 恒空——校验按当前所选类型放行 credit，否则永远卡在「请先选好商品」。
    // 原生 credit 事件的 missing 只有 party/amount，本就不含 product/quantity，不受影响。
    if (c.event_type !== 'credit' && missing.indexOf('product') >= 0 && !product) {
      wx.showToast({ title: '请先选好商品', icon: 'none' }); return;
    }

    var qStr = String(c.quantity == null ? '' : c.quantity).trim();
    var qNum = Number(qStr);
    if (qStr !== '' && (!isFinite(qNum) || !/^-?\d+(\.\d+)?$/.test(qStr))) {
      wx.showToast({ title: '数量请输入数字', icon: 'none' }); return;
    }
    // 修复（MOD-62）：数量<=0 会被 confirm 落一条脏流水（后端上限 100000）——前端与后端口径对齐拦截
    if (qStr !== '' && (qNum <= 0 || qNum > 100000)) {
      wx.showToast({ title: qNum <= 0 ? '数量需大于 0' : '数量需不超过 100000', icon: 'none' }); return;
    }
    if (c.event_type !== 'credit' && missing.indexOf('quantity') >= 0 && qStr === '') {
      wx.showToast({ title: '请补充数量', icon: 'none' }); return;
    }

    var aStr = String(c.amount == null ? '' : c.amount).trim();
    var aNum = Number(aStr);
    if (aStr !== '' && (!isFinite(aNum) || !/^-?\d+(\.\d+)?$/.test(aStr))) {
      wx.showToast({ title: '金额请输入数字', icon: 'none' }); return;
    }
    // 契约对齐：后端 corrections 金额白名单 0~1000000，前端先拦一次省一次失败往返。
    if (aStr !== '' && (aNum < 0 || aNum > 1000000)) {
      wx.showToast({ title: '金额需在 0~1000000 元之间', icon: 'none' }); return;
    }
    // 修复（MOD-61）：后端 /voice/confirm 复检 total_amount<=0 直接 400——
    // 金额=0 能保存纠错但确认必败，前端与 confirm 口径对齐拦 0
    if (aStr !== '' && aNum === 0) {
      wx.showToast({ title: '金额需大于 0（确认时后端会拒绝 0 金额）', icon: 'none' }); return;
    }

    // 赊账/回款（v3.4）：客户名必填（后端 confirm 同校验，先拦省一次往返）
    var party = (c.party || '').trim();
    // P2 兜底：voice.wxml 客户名输入未设 maxlength，提交前截断 50 字符，
    // 防超长文本打穿后端 party_name 长度限制。
    if (party.length > 50) party = party.slice(0, 50);
    if (c.event_type === 'credit' && !party) {
      wx.showToast({ title: '请填客户名字，如：老王', icon: 'none' }); return;
    }

    var corrections = {};
    if (product && product !== (record.product || '')) corrections.product = product;
    if (qStr !== '' && qNum !== record.quantity) corrections.quantity = qNum;
    if (aStr !== '' && aNum !== record.total_amount) corrections.total_amount = aNum;
    // 类型/方向纠错（v3.3）：只在纠错卡里改过且与解析值不同时才提交（五值枚举）。
    if (c.event_type && c.event_type !== (record.event_type || '')) corrections.event_type = c.event_type;
    // 客户名纠错（v3.4）：credit 事件专用，只在改过且与解析值不同时提交
    if (c.event_type === 'credit' && party && party !== (record.party_name || '')) {
      corrections.party_name = party;
    }

    if (Object.keys(corrections).length === 0) {
      wx.showToast({ title: '没有改动，直接点「确认入账」即可', icon: 'none' });
      return;
    }

    var self = this;
    this.setData({ correction: Object.assign({}, c, { submitting: true }) });
    app.request({
      url: '/voice/correct',
      method: 'POST',
      data: { voice_log_id: c.voice_log_id, corrections: corrections },
    }).then(function (res) {
      var newParsed = (res && res.parsed) || Object.assign({}, record, corrections);
      self.setData({ correction: null });
      if (self.data.parsedEvents && self.data.parsedEvents.length > 1) {
        // 多意图：只更新被改的那一笔，再对该笔走确认。
        self.setData({
          parsedEvents: self.data.parsedEvents.map(function (ev) {
            return ev.voice_log_id === c.voice_log_id
              ? Object.assign({}, ev, newParsed, { _key: ev._key, _confirmed: ev._confirmed })
              : ev;
          }),
        });
      } else {
        self.setData({ parsed: Object.assign({}, self.data.parsed, newParsed) });
      }
      var target = Object.assign({}, newParsed, { voice_log_id: c.voice_log_id });
      // 修正后立即尝试确认；若仍缺字段会被 _confirmEvent 防呆拦下。
      return self._confirmEvent(target);
    }).catch(function (err) {
      // app 层已弹后端 detail，不覆盖；卡片留在原地等摊主改。
      if (self.data.correction) {
        self.setData({ correction: Object.assign({}, self.data.correction, { submitting: false }) });
      }
      // P2：纠错卡「保存并确认」走 /voice/correct，商品不在目录时后端同样返回
      // 400「未找到商品“X”，请先在商品目录添加…」——与确认链路共用同一套
      // 「去添加」建档引导；卡片保留，建档回来可直接重试。
      var detail = err && err.body && (err.body.detail || err.body.message);
      detail = typeof detail === 'string' ? detail : '';
      if (detail.indexOf('未找到商品') >= 0 || detail.indexOf('请先在商品目录') >= 0) {
        self._showCatalogGuide(detail);
      }
    });
  },

  resetToIdle: function () {
    // 离开/重置时一并清理暂存路径、多意图/纠错卡状态与残留打字定时器。
    this._bumpParseSeq();
    this._pendingUploadPath = null;
    this._confirmAllRunning = false;
    this._stateBeforeRespeak = null;
    this._clearTypingTimer();
    this.setData({
      state: 'idle', asrText: '', textInput: '', parsed: null, streamingText: '',
      pendingUploadExists: false,
      parsedEvents: null, parseWarning: '', confirmedCount: 0,
      showRecords: false, correction: null, advisorAnswer: null,
    });
  },
  sayAgain: function () { this.resetToIdle(); },

  /** 麦克风权限被拒时的唯一破局入口：openSetting 必须由用户点按触发 */
  openMicSetting: function () {
    var self = this;
    wx.openSetting({
      success: function (res) {
        if (res.authSetting && res.authSetting['scope.record']) {
          self.setData({ micDenied: false, state: 'idle' });
          wx.showToast({ title: '麦克风已开启，请再试一次', icon: 'none' });
        } else {
          wx.showToast({ title: '仍未开启，可先用文字记账', icon: 'none' });
        }
      },
      fail: function () {
        wx.showToast({ title: '请到右上角设置里开启麦克风', icon: 'none' });
      },
    });
  },

  // done（可选）：完成回调——今日计数与最近记录两请求都 settle（成功或失败兜底）后
  // 触发一次，下拉刷新用它把 stopPullDownRefresh 从固定延时改为数据回来即停。
  loadTodayCount: function (done) {
    var self = this;
    var tasks = [
      app.request({ url: '/voice/today-count' })
        .then(function (res) { self.setData({ todayCount: (res && res.today_count) || 0 }); })
        .catch(function () {}),
      this.loadRecentLogs(),
    ];
    // 两请求各自带 catch，Promise.all 必 resolve；无回调的既有调用保持原行为。
    if (typeof done === 'function') Promise.all(tasks).then(done);
  },

  loadRecentLogs: function () {
    var self = this;
    return app.request({ url: '/voice/logs', data: { page: 1, limit: 20 } })
      .then(function (res) { self.setData({ recentLogs: (res || []).slice(0, 5) }); })
      .catch(function () {});
  },

  voidRecord: function (e) {
    var self = this;
    var logId = e.currentTarget.dataset.id;
    if (!logId) return;
    ui.danger({
      title: '撤销确认', content: '撤销后库存和批次将自动回滚，确定撤销吗？',
      consequence: '这笔流水会从台账撤销，相关库存与批次数量回滚，无法自动恢复。',
      confirmText: '确定', cancelText: '取消',
    }).then(function (ok) {
      if (ok) {
        app.request({ url: '/voice/' + logId + '/void', method: 'POST', data: { reason: '用户手动撤销' } })
          .then(function () { wx.showToast({ title: '已撤销', icon: 'success' }); self.loadTodayCount(); })
          .catch(function () {});
      }
    });
  },
});
