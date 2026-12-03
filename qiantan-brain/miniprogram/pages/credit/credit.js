/** 赊账客户 — 从运营页拆分的独立模块（2026-10-24 ops 拆分重构）
 *
 * 职责：应收账款账龄看板 + 客户列表/搜索/明细 + 回款 + 委婉催款话术 + 催一催转发。
 * 数据源与原 ops 页完全一致（/ops/customers 系列），原 ops ?tab=customers 深链重定向至此。
 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var TimeFormat = require('../../utils/time-format');
var debtPoster = require('../../utils/debt-poster');

var fmt = {
  fixed: function (v, n) { var x = Number(v) || 0; return x.toFixed(n === undefined ? 2 : n); },
};

Page({
  behaviors: [skinBehavior],

  data: {
    skin: '', loading: true, customersError: false,
    customers: [], filteredCustomers: [], customerSearch: '',
    creditFilter: 'all', overLimitCount: 0, blockedCount: 0,
    totalCreditBalance: 0,
    agingNormal: { count: 0, amount: 0 },
    agingFollow: { count: 0, amount: 0 },
    agingHighRisk: { count: 0, amount: 0 },
    agingBar: { normalPct: 0, followPct: 0, highRiskPct: 0 },
    showCustomerLedger: false, customerLedger: null, ledgerName: '',
    showRepayForm: false, repaySubmitting: false, repayForm: { customer_name: '', amount: '' },
    showPoliteReminderModal: false, politeReminderTemplates: [], politeReminderCustomer: null,
    // 信用档案：额度 / 账期 / 停赊（后端 customer_credit_profiles 已支持）
    showCreditProfileForm: false, creditProfileSubmitting: false, creditProfileLoading: false,
    creditProfileForm: {
      customer_name: '', credit_limit: '', default_credit_days: '',
      is_blocked: false, block_reason: '', notes: '',
    },
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () { this.applySkinClass && this.applySkinClass(app.resolveSkin()); },
  onShow: function () { this.applySkinClass && this.applySkinClass(app.resolveSkin()); this.loadCustomers(); },

  onPullDownRefresh: function () {
    this.loadCustomers().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  stopMaskTap: function () {},

  /** 空态引导：去收银台开单（pos 非 tabBar 页，用 navigateTo） */
  goPos: function () {
    wx.navigateTo({ url: '/pages/pos/pos' });
  },

  loadCustomers: function () {
    var self = this;
    this.setData({ customersError: false, loading: true });
    return app.request({ url: '/ops/customers' }).then(function (data) {
      var list = (data || []).map(function (c) {
        // last_transaction 是 naive UTC，直接截日期会跨零点错一天
        c.lastTxnText = c.last_transaction ? TimeFormat.cstDate(c.last_transaction) : '';
        return c;
      });
      // 逾期整组置顶，组内保持后端原序（稳定拼接）
      var overdue = list.filter(function (c) { return !!c.is_overdue; });
      var normal = list.filter(function (c) { return !c.is_overdue; });
      var sorted = overdue.concat(normal);

      var totalCredit = 0;
      var normalBucket = { count: 0, amount: 0 };
      var followBucket = { count: 0, amount: 0 };
      var highRiskBucket = { count: 0, amount: 0 };
      var overLimitCount = 0;
      var blockedCount = 0;
      list.forEach(function (c) {
        var b = Number(c.balance) || 0;
        if (c.is_blocked) blockedCount += 1;
        else if (c.credit_limit != null && b > Number(c.credit_limit)) overLimitCount += 1;
        if (b > 0) {
          totalCredit += b;
          var days = Number(c.overdue_days) || 0;
          if (c.is_overdue || days > 30) { highRiskBucket.count += 1; highRiskBucket.amount += b; }
          else if (days > 7) { followBucket.count += 1; followBucket.amount += b; }
          else { normalBucket.count += 1; normalBucket.amount += b; }
        }
      });
      var normPct = totalCredit > 0 ? Math.round((normalBucket.amount / totalCredit) * 100) : 0;
      var folPct = totalCredit > 0 ? Math.round((followBucket.amount / totalCredit) * 100) : 0;
      var highPct = totalCredit > 0 ? Math.max(0, 100 - normPct - folPct) : 0;

      self.setData({
        loading: false,
        customers: sorted,
        overLimitCount: overLimitCount, blockedCount: blockedCount,
        totalCreditBalance: totalCredit,
        agingNormal: normalBucket, agingFollow: followBucket, agingHighRisk: highRiskBucket,
        agingBar: { normalPct: normPct, followPct: folPct, highRiskPct: highPct }
      }, function () { self._applyCustomerFilters(); });
    }).catch(function () {
      self.setData({ loading: false, customers: [], filteredCustomers: [], totalCreditBalance: 0, customersError: true });
      wx.showToast({ title: '客户账款加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  // 「催一催」行内按钮（open-type=share）构造人工催款卡。
  // path 落免登录轻页 pages/debt-remind（顾客微信无摊主登录态，落首页会被
  // app.onLaunch reLaunch 到摊主登录页——既无欠款上下文也看到敏感入口）。
  onShareAppMessage: function (res) {
    var fallback = { title: '千摊智脑 · 摊主经营好帮手', path: '/pages/index/index' };
    if (!res || res.from !== 'button') return fallback;
    var d = (res.target && res.target.dataset) || {};
    if (!d.name) return fallback;
    var amount = Number(d.amount) || 0;
    var yuan = amount % 1 === 0 ? String(amount) : amount.toFixed(2);
    return {
      title: d.name + '：您在摊位还有 ' + yuan + ' 元没结哦',
      path: '/pages/debt-remind/debt-remind?name=' + encodeURIComponent(d.name)
        + '&amount=' + encodeURIComponent(yuan),
    };
  },

  onCustomerSearch: function (e) {
    this.setData({ customerSearch: e.detail.value }, this._applyCustomerFilters.bind(this));
  },

  onCustomerSearchClear: function () {
    this.setData({ customerSearch: '' }, this._applyCustomerFilters.bind(this));
  },

  switchCreditFilter: function (e) {
    var k = e.currentTarget.dataset.k || 'all';
    this.setData({ creditFilter: k }, this._applyCustomerFilters.bind(this));
  },

  /** 搜索 + 风险筛选（全部 / 超额度 / 已停赊）统一在这里收敛 */
  _applyCustomerFilters: function () {
    var kw = (this.data.customerSearch || '').trim().toLowerCase();
    var f = this.data.creditFilter || 'all';
    var filtered = (this.data.customers || []).filter(function (c) {
      if (f === 'blocked' && !c.is_blocked) return false;
      if (f === 'over') {
        if (c.is_blocked) return false;
        if (c.credit_limit == null || Number(c.balance) <= Number(c.credit_limit)) return false;
      }
      return !kw || (c.customer_name || '').toLowerCase().indexOf(kw) >= 0;
    });
    this.setData({ filteredCustomers: filtered });
  },

  viewCustomerLedger: function (e) {
    var name = e.currentTarget.dataset.name, self = this;
    wx.showLoading({ title: '加载中...' });
    return app.request({ url: '/ops/customers/' + encodeURIComponent(name) + '/ledger' }).then(function (data) {
      wx.hideLoading();
      // 修复（MOD-92）：渲染每笔日期（后端 items 已带 created_at，naive-UTC 统一转 CST）
      if (data && Array.isArray(data.items)) {
        data.items = data.items.map(function (it) {
          it.created_at_text = it.created_at ? TimeFormat.cstTime(it.created_at) : '';
          return it;
        });
      }
      self.setData({ showCustomerLedger: true, customerLedger: data, ledgerName: name });
      return data;
    }).catch(function (err) {
      wx.hideLoading();
      wx.showToast({ title: (err.body && err.body.detail) || '明细加载失败', icon: 'none' });
      return null;
    });
  },
  closeLedger: function () { this.setData({ showCustomerLedger: false }); },

  /**
   * Phase 3 · Round 10：复制微信对账单明细到剪贴板
   */
  copyCustomerStatement: function () {
    var ledger = this.data.customerLedger;
    var name = this.data.ledgerName || (ledger && ledger.customer_name) || '熟客';
    if (!ledger) {
      wx.showToast({ title: '请先打开客户明细', icon: 'none' });
      return '';
    }
    var stall = (app.globalData && app.globalData.merchant && app.globalData.merchant.name)
      || (app.globalData && app.globalData.merchantName)
      || '千摊小铺';
    var text = debtPoster.formatCustomerStatementText({
      customerName: name,
      stallName: stall,
      totalCharge: ledger.total_charge,
      totalRepay: ledger.total_repay,
      balance: ledger.balance,
      items: ledger.items || []
    });
    wx.setClipboardData({
      data: text,
      success: function () {
        try { var haptic = require('../../utils/haptic'); haptic.success(); } catch (err) {}
        wx.showToast({ title: '对账单已复制，可发微信', icon: 'success' });
      }
    });
    return text;
  },

  openPoliteReminder: function (e) {
    var name = e.currentTarget.dataset.name;
    var customer = (this.data.customers || []).find(function (c) { return c.customer_name === name; });
    if (!customer) return;
    var amt = Number(customer.balance) || 0;
    var stall = (app.globalData.merchant && app.globalData.merchant.name) || app.globalData.merchantName || '千摊小铺';
    var rounded = Math.floor(amt);
    var templates = [
      {
        tag: '客气日常版', tone: 'normal', desc: '语气轻松礼貌，适合平时常来买菜的老熟客',
        text: '【' + stall + ' 对账温馨提示】\n' + customer.customer_name + '您好，最近档口盘账，您上次留的菜钱 ¥' + amt.toFixed(2) + ' 元，您有空方便微信转我就成，祝您生活愉快多谢照顾生意啦！',
      },
      {
        tag: '新货尝鲜版', tone: 'fresh', desc: '用新到优质生鲜做由头，既促回访又化解尴尬',
        text: '【' + stall + ' 尝鲜留菜】\n' + customer.customer_name + '您好，今天档口刚到了批特鲜的时令生鲜，给您预留了一份！您顺路来店里尝尝鲜，顺便结下上次的余款哈～',
      },
      {
        tag: '月末凑整抹零版', tone: 'discount', desc: '主动抹零显大方，给顾客台阶和优惠感',
        text: '【' + stall + ' 熟客感恩抹零】\n' + customer.customer_name + '您好，月末给老主顾做账目整理，您账上的 ¥' + amt.toFixed(2) + ' 零头直接给您抹掉，按整 ¥' + rounded + ' 结清就成，多谢老哥一直以来的信赖！',
      }
    ];
    this.setData({ showPoliteReminderModal: true, politeReminderTemplates: templates, politeReminderCustomer: customer });
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (err) {}
  },
  closePoliteReminder: function () { this.setData({ showPoliteReminderModal: false }); },
  copyPoliteTemplate: function (e) {
    var text = e.currentTarget.dataset.text;
    if (!text) return;
    wx.setClipboardData({
      data: text,
      success: function () {
        try { var haptic = require('../../utils/haptic'); haptic.medium(); } catch (err) {}
        wx.showToast({ title: '文案已复制，可发微信', icon: 'success' });
      }
    });
  },

  // 生成对账小票海报规范 (Canvas 2D / 优雅对账)
  generateDebtPoster: function () {
    var c = this.data.politeReminderCustomer;
    if (!c) return;
    try { var haptic = require('../../utils/haptic'); haptic.light(); } catch (err) {}
    var stall = (app.globalData.merchant && app.globalData.merchant.name) || app.globalData.merchantName || '千摊小铺';
    var spec = debtPoster.buildDebtPosterSpec({
      customerName: c.customer_name,
      amount: Number(c.balance) || 0,
      stallName: stall,
      note: '千摊智脑熟客账目清晰，多谢老朋友信任！'
    });
    ui.alert({
      title: '对账小票海报已就绪',
      content: spec.debtInfo.customerName + ' · 待结余额 ' + spec.debtInfo.amountText + '\n高清卡片 (' + spec.width + '×' + spec.height + 'px) 规范生成完毕，已支持一键分享。',
      confirmText: '知道啦'
    });
  },

  // ── 信用档案（额度 / 账期 / 停赊）──────────────────────
  openCreditProfile: function (e) {
    var name = e.currentTarget.dataset.name;
    if (!name || this.data.creditProfileLoading) return;
    var self = this;
    this.setData({ creditProfileLoading: true });
    wx.showLoading({ title: '读取信用档案…' });
    app.request({ url: '/ops/customers/' + encodeURIComponent(name) + '/credit-profile' })
      .then(function (d) {
        wx.hideLoading();
        self.setData({
          creditProfileLoading: false,
          showCreditProfileForm: true,
          creditProfileForm: {
            customer_name: name,
            credit_limit: d && d.credit_limit != null ? String(d.credit_limit) : '',
            default_credit_days: d && d.default_credit_days != null ? String(d.default_credit_days) : '',
            is_blocked: !!(d && d.is_blocked),
            block_reason: (d && d.block_reason) || '',
            notes: (d && d.notes) || '',
          },
        });
      }).catch(function (err) {
        wx.hideLoading();
        self.setData({ creditProfileLoading: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '信用档案读取失败', icon: 'none' });
      });
  },

  closeCreditProfile: function () {
    if (!this.data.creditProfileSubmitting) this.setData({ showCreditProfileForm: false });
  },

  onCreditProfileField: function (e) {
    var field = e.currentTarget.dataset.field;
    var patch = {};
    patch['creditProfileForm.' + field] = e.detail.value;
    this.setData(patch);
  },

  onCreditBlockedChange: function (e) {
    this.setData({ 'creditProfileForm.is_blocked': !!e.detail.value });
  },

  submitCreditProfile: function () {
    if (this.data.creditProfileSubmitting) return;
    var f = this.data.creditProfileForm;
    var limitRaw = String(f.credit_limit || '').trim();
    var daysRaw = String(f.default_credit_days || '').trim();
    var limit = limitRaw === '' ? null : Number(limitRaw);
    var days = daysRaw === '' ? null : Number(daysRaw);
    if (limit !== null && (!isFinite(limit) || !/^\d+(\.\d+)?$/.test(limitRaw) || limit < 0 || limit > 1e7)) {
      wx.showToast({ title: '额度需在 0~1000 万之间', icon: 'none' });
      return;
    }
    if (days !== null && (!isFinite(days) || !/^\d+$/.test(daysRaw) || days < 0 || days > 3650)) {
      wx.showToast({ title: '账期需为 0~3650 之间的整数天', icon: 'none' });
      return;
    }
    var self = this;
    var blockReason = String(f.block_reason || '').trim();
    this.setData({ creditProfileSubmitting: true });
    app.request({
      url: '/ops/customers/credit-profile', method: 'POST',
      data: {
        customer_name: f.customer_name,
        credit_limit: limit,
        default_credit_days: days,
        is_blocked: !!f.is_blocked,
        block_reason: f.is_blocked ? (blockReason || '手动停赊') : null,
        notes: String(f.notes || '').trim() || null,
      },
    }).then(function () {
      self.setData({ showCreditProfileForm: false, creditProfileSubmitting: false });
      wx.showToast({ title: '赊账设置已保存', icon: 'success' });
      self.loadCustomers();
    }).catch(function (err) {
      self.setData({ creditProfileSubmitting: false });
      wx.showToast({ title: (err && err.body && err.body.detail) || '保存失败，请重试', icon: 'none' });
    });
  },

  openRepay: function (e) {
    // MOD-86 + 弱网重试闭环：幂等键在打开回款表单时生成一次存 data，
    // 本次表单内失败重试复用同一键 —— 后端 /ops/customers/repay 锁后预检 +
    // 唯一约束回查重放（operations.py V2-H2），命中即返回原结果不重复扣欠款。
    // （原实现每次 submitRepay 重新生成键，超时重发必换新键，服务端永远
    // 无法命中重放 → 弱网下重复记回款。与 purchase.js openPayment 同款惯例。）
    this.setData({
      showRepayForm: true,
      repayForm: { customer_name: e.currentTarget.dataset.name, amount: '' },
      repayIdempotencyKey: 'repay-' + Date.now() + '-' + Math.floor(Math.random() * 1000000), // ≤64 列宽，不含客户名
    });
  },
  closeRepay: function () { if (!this.data.repaySubmitting) this.setData({ showRepayForm: false }); },
  onRepayField: function (e) { var f = e.currentTarget.dataset.field; var d = {}; d['repayForm.' + f] = e.detail.value; this.setData(d); },
  submitRepay: function () {
    var self = this, rf = this.data.repayForm;
    if (this.data.repaySubmitting) return;
    var amount = Number(rf.amount);
    if (!isFinite(amount) || amount <= 0) { wx.showToast({ title: '请输入有效金额', icon: 'none' }); return; }
    var customer = (this.data.customers || []).find(function (c) { return c.customer_name === rf.customer_name; });
    if (customer && Math.round(amount * 100) > Math.round(Number(customer.balance || 0) * 100)) {
      wx.showToast({ title: '回款金额不能超过当前欠款', icon: 'none' });
      return;
    }
    this.setData({ repaySubmitting: true });
    app.request({ url: '/ops/customers/repay', method: 'POST', data: { customer_name: rf.customer_name, amount: amount, idempotency_key: this.data.repayIdempotencyKey } })
      .then(function () {
        self.setData({ showRepayForm: false, repaySubmitting: false });
        wx.showToast({ title: '回款已记录', icon: 'success' }); self.loadCustomers();
      }).catch(function (err) {
        self.setData({ repaySubmitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '回款记录失败', icon: 'none' });
      });
  },
});
