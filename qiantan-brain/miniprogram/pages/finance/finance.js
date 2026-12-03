/** 财务 v3.2 — 费用、月报、发票与支付渠道对账 */
var app = getApp();
var ui = require('../../utils/ui');
var PermissionGate = require('../../utils/permission-gate');

function localDate(d) {
  d = d || new Date();
  var pad = function (n) { return n < 10 ? '0' + n : String(n); };
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
}
function localMonth(d) { return localDate(d).slice(0, 7); }

Page({
  data: {
    skin: '', loading: false, submitting: false, invoiceLoading: false, tab: 'expenses',
    expensesLoaded: false, invoicesLoaded: false, reportLoaded: false, loadError: false,
    expensesError: false, reportError: false, invoiceError: false, reconError: false,
    // 费用
    expenses: [], showExpForm: false,
    expForm: { category: 'rent', amount: '', description: '', expense_date: '', payment_method: 'cash' },
    evaluatedAmountText: '',
    expFilterPeriod: 'current', expFilterCategory: 'all',
    expCustomStart: localDate(), expCustomEnd: localDate(),
    hideZeroNoise: true, onlyLargeAmount: false,
    noiseCount: 0, rawExpensesCount: 0, filteredExpensesTotalText: '0.00',
    undoState: { visible: false, title: '', countdown: 3 },
    showBackToTop: false,
    // 月报
    month: localMonth(), monthlyReport: null, reportLoading: false,
    financeBars: [],
    // 发票
    invoices: [], showInvForm: false, expenseSubmitting: false, invoiceSubmitting: false,
    invForm: { invoice_number: '', supplier_name: '', amount: '', invoice_date: '' },
    invPeriod: 'all',
    // 支付对账
    reconDate: localDate(), reconChannel: 'wechat', reconLoading: false, reconUploading: false,
    reconTasks: [], reconResult: null, reconDifferences: [], selectedReconTaskId: '',
    reconPeriod: 'all', reconLoaded: false,
    // 帮工分账（T3）：权限 view_profit（owner/manager），无权限整块隐藏
    // finTabs 预置全量避免首帧闪空，onShow 按身份重建
    // v5 轻量重组（2026-10-24）：查钱三件套（费用/月报/对账）在前，工具（钱箱/发票/分账/导出）在后；
    // 文案精简防 7 tab 在窄屏挤压
    finTabs: [
      { k: 'expenses', l: '费用' }, { k: 'report', l: '月报' }, { k: 'recon', l: '对账' },
      { k: 'cashdrawer', l: '钱箱' }, { k: 'invoices', l: '发票' }, { k: 'shares', l: '分账' }, { k: 'export', l: '导出' },
    ],
    canViewShares: true,
    sharesDate: localDate(), shares: [], sharesTotal: 0, sharesCount: 0, hasPercentShare: false,
    sharesLoading: false, sharesLoaded: false, sharesError: false,
    showShareForm: false, shareSubmitting: false, staffOptions: [],
    shareForm: { staff_name: '', staff_id: null, basis: 'fixed', amount: '', note: '' },

    // 现金钱箱点钞盘点器
    // cashDemoFilled：当前清点值是否来自示范数据（页面初始面额即为示范盘点值，
    // 「填入示范盘点」也会置位；手动增减/清零后清除）。置位时交割单印示范水印、
    // 不印「盘点人已核验」——防止演示值直接变成无水印的假交割凭据。
    cashDemoFilled: true,
    cashDenominations: [
      { key: 'd100', label: '100元', value: 100, count: 5, type: 'note' },
      { key: 'd50',  label: '50元',  value: 50,  count: 4, type: 'note' },
      { key: 'd20',  label: '20元',  value: 20,  count: 8, type: 'note' },
      { key: 'd10',  label: '10元',  value: 10,  count: 12, type: 'note' },
      { key: 'd5',   label: '5元',   value: 5,   count: 10, type: 'note' },
      { key: 'd1',   label: '1元',   value: 1,   count: 25, type: 'coin' },
      { key: 'd05',  label: '5角',   value: 0.5, count: 14, type: 'coin' },
      { key: 'd01',  label: '1角',   value: 0.1, count: 10, type: 'coin' },
    ],
    floatCash: 200.0, // 备用找零金（摊主可在钱箱页点按修改）
    systemCashExpected: 0, // 系统记录的今日现金收入：进钱箱 tab 实时拉取日结接口，不再写死演示值
    systemCashExpectedLoaded: false, // 应收现金是否取数成功（失败时禁用账实比对，防假基数交割）
    totalActualCash: 0,
    netCashToBank: 0,
    cashDiscrepancy: 0,
    showCashAuditModal: false,
    cashAuditVoucherText: '',
  },

  onShow: function () {
    // 财务任一权限即可进入（费用/日结/导出）；无权限员工直接回退
    if (!PermissionGate.guard(['view_profit', 'daily_settle', 'export_data'])) return;
    var skin = app.resolveSkin();
    // 分账权限：owner 全权；员工身份按 currentStaff.permissions 判 view_profit
    var canShares = app.hasPermission('view_profit');
    var finTabs = this._buildTabs(canShares);
    var patch = {
      skin: 'skin-' + skin, skinLabel: app.getSkinLabel(skin), month: this.data.month || localMonth(),
      uiDark: app.globalData.theme === 'dark',
      elderMode: !!app.globalData.elderMode,
      reduce: !!(app.globalData && app.globalData.reduceMotion),
      canViewShares: canShares, finTabs: finTabs, sharesDate: localDate(),
    };
    // MOD-13①：当前 tab 不在本次权限构建的 tab 集合内（身份切换/权限被收回/
    // 仅持 export_data 的默认 tab）→ 回退到第一个可用 tab，避免整屏 403
    var curTab = this.data.tab;
    var tabAvailable = finTabs.some(function (t) { return t.k === curTab; });
    if (!tabAvailable && finTabs.length) patch.tab = finTabs[0].k;
    this.setData(patch);
    this.loadTab();
    // hero「本月净利」不该只在月报 tab 有数：进页预取一次（view_profit 门内才拉，避免员工 403 弹错）
    if (canShares && this.data.tab !== 'report' && !this.data.reportLoaded) this.loadReport();
    // hero「归档发票」同理：发票计数无权限门，进页预取一次
    if (this.data.tab !== 'invoices' && !this.data.invoicesLoaded && !this.data.invoiceLoading) this.loadInvoices();
  },

  onPullDownRefresh: function () {
    var stop = function () { wx.stopPullDownRefresh(); };
    if (!PermissionGate.guard(['view_profit', 'daily_settle', 'export_data'])) {
      stop();
      return;
    }
    try {
      var tab = this.data.tab;
      var tasks = [];
      if (tab === 'export') {
        tasks.push(this.loadInvoices());
        if (app.hasPermission('view_profit')) tasks.push(this.loadExpenses());
        if (app.hasPermission('daily_settle')) tasks.push(this.loadReconciliation());
      } else {
        tasks.push(this.loadTab());
        if (tab === 'recon' && this.data.selectedReconTaskId) {
          tasks.push(this.loadReconDifferences(this.data.selectedReconTaskId));
        }
      }
      if (app.hasPermission('view_profit') && tab !== 'report' && !this.data.reportLoaded && !this.data.reportLoading) {
        tasks.push(this.loadReport());
      }
      if (tab !== 'invoices' && tab !== 'export' && !this.data.invoicesLoaded && !this.data.invoiceLoading) {
        tasks.push(this.loadInvoices());
      }
      Promise.all(tasks.map(function (p) {
        return Promise.resolve(p).catch(function () {});
      })).then(stop, stop);
    } catch (e) {
      stop();
    }
  },

  onUnload: function () {
    // 撤销倒计时是页内计时器，卸载后继续跑会对已销毁页面 setData；
    // 此时用户已看不到撤销条，按「等待期满」语义立即提交删除，避免删单静默丢失。
    if (this._undoTimer) {
      clearInterval(this._undoTimer);
      this._undoTimer = null;
    }
    if (this._pendingDeleteId) {
      this._flushPendingDelete();
    }
    require('../../utils/page-cleanup').cleanup(this);
  },

  // 财务 tab 列表按权限构建：无 view_profit 时不出现「费用/月报/分账」入口，
  // 无 daily_settle 时不出现「对账」——这三 tab 后端挂对应权限，进了只吃 403
  // （MOD-13①：仅持 export_data 的 market_admin 此前在费用/月报 tab 恒 403 无限循环）
  _buildTabs: function (canShares) {
    var canProfit = app.hasPermission('view_profit');
    var canSettle = app.hasPermission('daily_settle');
    var tabs = [];
    if (canProfit) tabs.push({ k: 'expenses', l: '费用' });
    if (canProfit) tabs.push({ k: 'report', l: '月报' });
    if (canSettle) tabs.push({ k: 'recon', l: '对账' });
    tabs.push({ k: 'cashdrawer', l: '钱箱' });
    tabs.push({ k: 'invoices', l: '发票' });
    if (canShares) tabs.push({ k: 'shares', l: '分账' });
    tabs.push({ k: 'export', l: '导出' });
    return tabs;
  },

  switchTab: function (e) {
    this.setData({ tab: e.currentTarget.dataset.tab });
    this.loadTab();
  },

  // ── 现金钱箱点钞盘点器 ──
  calcCashTotals: function () {
    var denoms = this.data.cashDenominations;
    var totalActual = 0;
    // 面额小计 JS 侧预计算（toFixed(2)）：WXML 裸 {{item.value * item.count}}
    // 浮点乘法会把 0.1×3 渲染成 ¥0.30000000000000004（摊主数钱对账主界面）
    var denomsView = denoms.map(function (d) {
      var count = d.count || 0;
      totalActual += d.value * count;
      return Object.assign({}, d, {
        subtotalText: (Math.round(d.value * count * 100) / 100).toFixed(2)
      });
    });
    totalActual = Math.round(totalActual * 100) / 100;
    var floatCash = Number(this.data.floatCash) || 0;
    var netCash = Math.round((totalActual - floatCash) * 100) / 100;
    var expected = Number(this.data.systemCashExpected) || 0;
    var discrepancy = Math.round((netCash - expected) * 100) / 100;

    this.setData({
      cashDenominations: denomsView,
      totalActualCash: totalActual.toFixed(2),
      netCashToBank: netCash.toFixed(2),
      cashDiscrepancy: discrepancy.toFixed(2)
    });
  },

  onDenomStep: function (e) {
    var key = e.currentTarget.dataset.key;
    var step = Number(e.currentTarget.dataset.step) || 1;
    var found = false;
    var denoms = this.data.cashDenominations.map(function (d) {
      if (d.key !== key) return d;
      found = true;
      return Object.assign({}, d, { count: Math.max(0, (d.count || 0) + step) });
    });
    if (found) {
      // 手动清点动作脱离示范数据态：交割单恢复正式口径
      this.setData({ cashDenominations: denoms, cashDemoFilled: false });
      this.calcCashTotals();
      try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (e) {}
    }
  },

  onResetCashCounts: function () {
    var denoms = this.data.cashDenominations.map(function (d) {
      return Object.assign({}, d, { count: 0 });
    });
    // 清零是真实盘点的起点：脱离示范数据态
    this.setData({ cashDenominations: denoms, cashDemoFilled: false });
    this.calcCashTotals();
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (e) {}
    wx.showToast({ title: '已清零', icon: 'none' });
  },

  onFillDemoCashCounts: function () {
    var self = this;
    // 生产钱箱工具条上的示范入口：误触会把演示值（合计 ¥1063）直接送进交割单，
    // 加二次确认拦截（不加 debugMode 门控——工程里 globalData.debugMode 从未
    // 被定义，恒 undefined 的开关不可依赖）
    ui.confirm({
      title: '填入示范盘点？',
      content: '将用演示面额数据（合计 ¥1063）覆盖当前清点值；生成的交割单会标注「示范数据」水印。正式盘点请逐一面额手动清点。',
    }).then(function (ok) {
      if (!ok) return;
      var denoms = [
        { key: 'd100', label: '100元', value: 100, count: 5, type: 'note' },
        { key: 'd50',  label: '50元',  value: 50,  count: 4, type: 'note' },
        { key: 'd20',  label: '20元',  value: 20,  count: 8, type: 'note' },
        { key: 'd10',  label: '10元',  value: 10,  count: 12, type: 'note' },
        { key: 'd5',   label: '5元',   value: 5,   count: 10, type: 'note' },
        { key: 'd1',   label: '1元',   value: 1,   count: 25, type: 'coin' },
        { key: 'd05',  label: '5角',   value: 0.5, count: 14, type: 'coin' },
        { key: 'd01',  label: '1角',   value: 0.1, count: 10, type: 'coin' },
      ];
      self.setData({ cashDenominations: denoms, cashDemoFilled: true });
      self.calcCashTotals();
      try { var haptic = require('../../utils/haptic'); haptic.success(); } catch (e) {}
      wx.showToast({ title: '已填入示范盘点', icon: 'success' });
    });
  },

  openCashAuditModal: function () {
    // 应收现金未取到（接口失败/无权限）时不生成交割单——交割单差异行若按 0 基数
    // 计算「账实相符」会误导摊主按假数交割
    if (!this.data.systemCashExpectedLoaded) {
      wx.showToast({ title: '系统应收现金未获取，无法核算差异', icon: 'none' });
      return;
    }
    try { var haptic = require('../../utils/haptic'); haptic.success(); } catch (e) {}
    var denoms = this.data.cashDenominations;
    var merchant = (app.globalData && app.globalData.merchantName) || '千摊智脑示范生鲜摊';
    var d = new Date();
    var timeStr = d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate() + ' ' + d.getHours() + ':' + (d.getMinutes() < 10 ? '0' : '') + d.getMinutes();

    var isDemo = !!this.data.cashDemoFilled;
    var lines = [
      '【' + merchant + ' · 晚市钱箱现金盘点审计交割单】',
      '盘点时间：' + timeStr,
      '--------------------------------',
      '【实物现钞清点明细】'
    ];
    // 示范数据水印：清点值来自页面初始示范值或「填入示范盘点」时，交割单
    // 明确标注来源并去掉「盘点人已核验」效力句——复制出去不能冒充真凭据
    if (isDemo) {
      lines.push('⚠【示范数据】本单基于演示盘点值（页面初始值或「填入示范盘点」），非真实清点结果，不得作为现金交割凭据。');
    }
    denoms.forEach(function (dm) {
      if (dm.count > 0) {
        lines.push('  • ' + dm.label + ' × ' + dm.count + ' 张/枚 = ¥' + (dm.value * dm.count).toFixed(2));
      }
    });
    lines.push('--------------------------------');
    lines.push('钱箱实存总计：¥' + this.data.totalActualCash);
    lines.push('留存找零备用金：¥' + Number(this.data.floatCash).toFixed(2));
    lines.push('今日应缴净现金：¥' + this.data.netCashToBank);
    lines.push('系统应收现金流水：¥' + Number(this.data.systemCashExpected).toFixed(2));
    var disc = Number(this.data.cashDiscrepancy);
    var discText = disc === 0 ? '✓ 账实完全相符 (0 误差)' : disc > 0 ? ('+¥' + disc.toFixed(2) + ' (盘盈)') : ('-¥' + Math.abs(disc).toFixed(2) + ' (盘亏)');
    lines.push('盘点差异核算：' + (isDemo ? discText + '（示范数据，无核算效力）' : discText));
    lines.push('--------------------------------');
    lines.push(isDemo
      ? '交接确认：（示范数据，未经真实核验）——请逐一面额清点真实现钞后再生成交割单。'
      : '交接确认：盘点人已核验，现钞如数锁入保险箱。');

    this.setData({
      showCashAuditModal: true,
      cashAuditVoucherText: lines.join('\n')
    });
  },

  closeCashAuditModal: function () {
    this.setData({ showCashAuditModal: false });
  },

  copyCashAuditText: function () {
    var self = this;
    try { var haptic = require('../../utils/haptic'); haptic.success(); } catch (e) {}
    wx.setClipboardData({
      data: this.data.cashAuditVoucherText,
      success: function () {
        wx.showToast({ title: '审计单已复制', icon: 'success' });
        self.setData({ showCashAuditModal: false });
      }
    });
  },

  // ── 数据导出：财务页直接导出费用/发票/对账，不再跳经营管理页 ──
  _shareCsv: function (type, csv, filename, rowCount) {
    if (!csv) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
    var fs = wx.getFileSystemManager();
    var filePath = wx.env.USER_DATA_PATH + '/export_' + type + '_' + Date.now() + '.csv';
    fs.writeFile({
      filePath: filePath, data: csv, encoding: 'utf8',
      success: function () {
        wx.shareFileMessage({
          filePath: filePath, fileName: filename || (type + '.csv'),
          success: function () { wx.showToast({ title: '已导出 ' + (rowCount != null ? rowCount : '') + ' 行', icon: 'success' }); },
          fail: function (err) { if (!(err && err.errMsg && err.errMsg.indexOf('cancel') >= 0)) wx.showToast({ title: '文件分享失败，请检查存储权限或稍后重试', icon: 'none' }); },
        });
      },
      fail: function () { wx.showToast({ title: '文件写入失败，请检查存储权限或稍后重试', icon: 'none' }); },
    });
  },

  _exportCSV: function (type, rows) {
    if (!rows || rows.length === 0) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
    var headers = Object.keys(rows[0]);
    var csv = '\uFEFF' + headers.join(',') + '\n';
    rows.forEach(function (row) {
      csv += headers.map(function (h) {
        var v = row[h];
        return v != null ? '"' + String(v).replace(/"/g, '""') + '"' : '';
      }).join(',') + '\n';
    });
    this._shareCsv(type, csv, type + '.csv', rows.length);
  },

  exportFinance: function (e) {
    var type = e.currentTarget.dataset.type;
    var rows = [];
    if (type === 'expenses') {
      rows = (this.data.expenses || []).map(function (x) {
        return { 日期: x.expense_date || '', 类别: x.category || '', 金额: x.amount != null ? x.amount : '', 描述: x.description || '' };
      });
    } else if (type === 'invoices') {
      rows = (this.data.invoices || []).map(function (x) {
        return { 发票号码: x.invoice_number || '', 开票方: x.supplier_name || '', 金额: x.amount != null ? x.amount : '', 日期: x.invoice_date || '' };
      });
    } else if (type === 'recon') {
      rows = (this.data.reconTasks || []).map(function (x) {
        return { 渠道: x.channel === 'wechat' ? '微信' : '支付宝', 日期: x.date || '', 系统金额: x.system_total != null ? x.system_total : '', 渠道金额: x.channel_total != null ? x.channel_total : '', 差额: x.diff_amount != null ? x.diff_amount : '', 匹配: x.matched_count != null ? x.matched_count : '', 状态: x.statusText || '' };
      });
    }
    // N7 F-03：空结果不再笼统「暂无数据可导出」——区分「加载中 / 未加载 / 确实为空」，
    // 并给「重新加载」可操作入口（默认路径已由 _prepareExportData 懒加载兜底）。
    if (!rows.length) {
      var busy = (type === 'recon' && this.data.reconLoading) ||
        (type === 'invoices' && this.data.invoiceLoading) ||
        (type === 'expenses' && this.data.loading);
      var self = this;
      ui.confirm({
        title: '暂无数据可导出',
        content: busy
          ? '数据仍在加载，请稍候再试；长时间无数据可下拉刷新重试。'
          : (type === 'recon'
            ? '对账数据尚未就绪或当前周期下无任务。点「重新加载」拉取对账任务，或到「对账」tab 调整周期。'
            : '当前筛选下暂无数据，可到对应 tab 调整日期 / 类别筛选后再导出。如需按日期导出全量，请用下方「到运营中心」入口。'),
        confirmText: '重新加载',
        cancelText: '取消'
      }).then(function (ok) {
        if (!ok) return;
        if (type === 'recon') self.loadReconciliation();
        else if (type === 'invoices') self.loadInvoices();
        else self.loadExpenses();
      });
      return;
    }
    this._exportCSV(type, rows);
  },

  // 按当前 Tab 加载数据(原 loadAll,改名避免误解为"加载全部")
  loadTab: function () {
    if (this.data.tab === 'expenses') return this.loadExpenses();
    if (this.data.tab === 'report') return this.loadReport();
    if (this.data.tab === 'cashdrawer') { this.calcCashTotals(); return this.loadCashExpected(); }
    if (this.data.tab === 'invoices') return this.loadInvoices();
    if (this.data.tab === 'recon') return this.loadReconciliation();
    if (this.data.tab === 'shares') return this.loadShares();
    if (this.data.tab === 'export') return this._prepareExportData();
    return Promise.resolve();
  },

  /** N7 F-03：进入「导出」tab 时懒加载三类数据源，修复默认路径下 reconTasks
   *  从未加载、点「导出对账」恒弹「暂无数据可导出」。按各 loaded / loading 标记
   *  守卫，避免与 onShow 的发票预取重复发请求。 */
  _prepareExportData: function () {
    var tasks = [];
    if (app.hasPermission('view_profit') && !this.data.expensesLoaded && !this.data.loading) tasks.push(this.loadExpenses());
    if (!this.data.invoicesLoaded && !this.data.invoiceLoading) tasks.push(this.loadInvoices());
    if (app.hasPermission('daily_settle') && !this.data.reconLoaded && !this.data.reconLoading) tasks.push(this.loadReconciliation());
    return Promise.all(tasks);
  },

  /** N7 F-03：全量导出引导。运营中心走后端全量端点（/ops/export/*，必填日期），
   *  与本页「当前筛选 / 已加载」口径不同，按真实能力把用户分流到对应入口。 */
  goOpsExport: function () {
    wx.navigateTo({ url: '/pages/ops/ops' });
  },

  // 钱箱「今日系统现金应收」真实取数：GET /pos/daily-settlement/{today}.cash_amount。
  // 原实现写死 865.0 演示值，摊主据此交割会掩盖真实账实差异。
  // silentError：仅持 daily_settle/export_data 的员工无 view_profit 会 403，不弹全局提示。
  loadCashExpected: function () {
    var self = this;
    return app.request({ url: '/pos/daily-settlement/' + localDate(), silentError: true })
      .then(function (d) {
        var cash = d && d.cash_amount != null ? Number(d.cash_amount) : 0;
        self.setData({ systemCashExpected: cash.toFixed(2), systemCashExpectedLoaded: true });
        self.calcCashTotals();
      })
      .catch(function () {
        // 取数失败：置 0 并标记未加载，账实比对/交割单据此禁用而非拿假基数计算
        self.setData({ systemCashExpected: '0.00', systemCashExpectedLoaded: false });
        self.calcCashTotals();
      });
  },

  // 备用找零金编辑入口：floatCash 参与差额核算，必须可由摊主按实际留存修改
  editFloatCash: function () {
    var self = this;
    ui.prompt({
      title: '设置留存找零金',
      placeholder: '请输入金额（元）',
      value: String(this.data.floatCash || ''),
      inputType: 'digit'
    }).then(function (content) {
      if (content === null) return; // 取消
      var v = Number((content || '').trim());
      if (!isFinite(v) || v < 0 || v > 100000) { wx.showToast({ title: '请输入 0~100000 的金额', icon: 'none' }); return; }
      self.setData({ floatCash: v });
      self.calcCashTotals();
    });
  },

  // ── 费用（支持时间快捷预设、自定义区间、过滤杂音与倒序线索） ──
  loadExpenses: function () {
    var self = this, today = new Date();
    var year = today.getFullYear();
    var month = today.getMonth();
    var start, end;
    var period = this.data.expFilterPeriod;

    if (period === 'today') {
      start = today;
      end = today;
    } else if (period === 'yesterday') {
      var yday = new Date(today.getTime() - 86400000);
      start = yday;
      end = yday;
    } else if (period === 'week') {
      var weekAgo = new Date(today.getTime() - 6 * 86400000);
      start = weekAgo;
      end = today;
    } else if (period === 'last') {
      start = new Date(year, month - 1, 1);
      end = new Date(year, month, 0);
    } else if (period === '3months') {
      start = new Date(year, month - 2, 1);
      end = today;
    } else if (period === 'custom') {
      var sStr = this.data.expCustomStart || localDate(today);
      var eStr = this.data.expCustomEnd || localDate(today);
      if (sStr > eStr) { var tmpS = sStr; sStr = eStr; eStr = tmpS; }
      start = new Date(sStr.replace(/-/g, '/'));
      end = new Date(eStr.replace(/-/g, '/'));
    } else { // 'current' 本月
      start = new Date(year, month, 1);
      end = today;
    }

    this.setData({ loading: true, expensesLoaded: false, expensesError: false, loadError: false });
    return app.request({
      url: '/expenses',
      data: { start: localDate(start), end: localDate(end) },
    }).then(function (data) {
      var rawList = data || [];
      var todayStr = localDate();
      var ydayStr = localDate(new Date(Date.now() - 86400000));

      // 倒序线索：最新日期与最新记录置顶
      rawList.sort(function (a, b) {
        var dDiff = (b.expense_date || '').localeCompare(a.expense_date || '');
        if (dDiff !== 0) return dDiff;
        return (Number(b.id) || 0) - (Number(a.id) || 0);
      });

      var cat = self.data.expFilterCategory;
      var hideZero = self.data.hideZeroNoise;
      var onlyLarge = self.data.onlyLargeAmount;

      var filtered = rawList.filter(function (e) {
        var amt = Number(e.amount) || 0;
        // 类别筛选
        if (cat !== 'all' && e.category !== cat) return false;
        // 过滤0元与微额杂音
        if (hideZero && amt <= 0) return false;
        // 仅看大额
        if (onlyLarge && amt < 100) return false;
        return true;
      });

      var noiseCount = rawList.length - filtered.length;
      var totalSum = 0;

      // 丰富展示字段与倒序时间线索
      var processed = filtered.map(function (item) {
        var copy = {};
        Object.keys(item).forEach(function (k) { copy[k] = item[k]; });
        var amt = Number(copy.amount) || 0;
        totalSum += amt;
        copy.amountText = amt.toFixed(2);

        // 倒序时间徽章线索
        var d = copy.expense_date || '';
        if (d === todayStr) {
          copy.timeClue = '今日';
          copy.timeClueTone = 'today';
        } else if (d === ydayStr) {
          copy.timeClue = '昨日';
          copy.timeClueTone = 'yesterday';
        } else if (d) {
          copy.timeClue = d.slice(5); // '10-23'
          copy.timeClueTone = 'earlier';
        } else {
          copy.timeClue = '未设';
          copy.timeClueTone = 'none';
        }

        // 类别图标映射
        var iconMap = {
          rent: 'home',
          utility: 'bolt',
          labor: 'users',
          fee: 'card',
          other: 'box'
        };
        copy.categoryGlyph = iconMap[copy.category] || 'box';
        copy.categoryLabel = copy.category === 'rent' ? '租金' :
          copy.category === 'utility' ? '水电' :
          copy.category === 'labor' ? '人工' :
          copy.category === 'fee' ? '手续费' : '其他';

        return copy;
      });

      self.setData({
        expenses: processed,
        rawExpensesCount: rawList.length,
        noiseCount: noiseCount,
        filteredExpensesTotalText: totalSum.toFixed(2),
        loading: false,
        expensesLoaded: true,
        expensesError: false,
        loadError: false,
      });
    }).catch(function () {
      self.setData({ expenses: [], loading: false, expensesLoaded: false, expensesError: true, loadError: true });
      wx.showToast({ title: '费用加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  changeExpPeriod: function (e) {
    this.setData({ expFilterPeriod: e.currentTarget.dataset.period });
    this.loadExpenses();
  },
  changeExpCat: function (e) {
    this.setData({ expFilterCategory: e.currentTarget.dataset.cat });
    this.loadExpenses();
  },
  // 自定义区间起止（原原生 picker，改走 ui.pickDate；quick:false 保证返回完整 YYYY-MM-DD）
  pickExpCustomStart: function () {
    var self = this;
    ui.pickDate({ value: this.data.expCustomStart, title: '选择开始日期', quick: false }).then(function (v) {
      if (!v) return;
      var end = self.data.expCustomEnd;
      if (end && v > end) {
        self.setData({ expCustomStart: end, expCustomEnd: v, expFilterPeriod: 'custom' });
        wx.showToast({ title: '已自动调整日期顺序', icon: 'none' });
      } else {
        self.setData({ expCustomStart: v, expFilterPeriod: 'custom' });
      }
      self.loadExpenses();
    });
  },
  pickExpCustomEnd: function () {
    var self = this;
    ui.pickDate({ value: this.data.expCustomEnd, title: '选择结束日期', quick: false }).then(function (v) {
      if (!v) return;
      var start = self.data.expCustomStart;
      if (start && v < start) {
        self.setData({ expCustomStart: v, expCustomEnd: start, expFilterPeriod: 'custom' });
        wx.showToast({ title: '已自动调整日期顺序', icon: 'none' });
      } else {
        self.setData({ expCustomEnd: v, expFilterPeriod: 'custom' });
      }
      self.loadExpenses();
    });
  },
  toggleHideZeroNoise: function () {
    this.setData({ hideZeroNoise: !this.data.hideZeroNoise });
    this.loadExpenses();
  },
  toggleOnlyLargeAmount: function () {
    this.setData({ onlyLargeAmount: !this.data.onlyLargeAmount });
    this.loadExpenses();
  },
  resetExpFilters: function () {
    this.setData({
      expFilterPeriod: 'current',
      expFilterCategory: 'all',
      hideZeroNoise: true,
      onlyLargeAmount: false,
    });
    this.loadExpenses();
  },

  openExpForm: function () {
    this.setData({ showExpForm: true, evaluatedAmountText: '', expForm: { category: 'rent', amount: '', description: '', expense_date: localDate(), payment_method: 'cash' } });
  },
  closeExpForm: function () { if (!this.data.expenseSubmitting) this.setData({ showExpForm: false, evaluatedAmountText: '' }); },
  // 阻止弹窗内部点击冒泡到遮罩层，保证金额等输入框保持焦点。
  stopMaskTap: function () {},

  // ── 安全嵌入式加减计算器 ──
  _evalFormula: function (str) {
    if (!str) return 0;
    var s = String(str).replace(/[^\d\.\+\-\*\/]/g, '').trim();
    if (!s) return 0;
    if (!/[\+\-\*\/]/.test(s)) return Number(s) || 0;
    try {
      var tokens = s.match(/(\d+(?:\.\d+)?|[\+\-\*\/])/g);
      if (!tokens || !tokens.length) return 0;
      var values = [Number(tokens[0])];
      var ops = [];
      for (var i = 1; i < tokens.length; i += 2) {
        var op = tokens[i];
        var val = Number(tokens[i + 1]);
        if (isNaN(val)) break;
        if (op === '*') {
          values[values.length - 1] = values[values.length - 1] * val;
        } else if (op === '/') {
          values[values.length - 1] = val !== 0 ? (values[values.length - 1] / val) : values[values.length - 1];
        } else {
          ops.push(op);
          values.push(val);
        }
      }
      var res = values[0];
      for (var j = 0; j < ops.length; j++) {
        if (ops[j] === '+') res += values[j + 1];
        else if (ops[j] === '-') res -= values[j + 1];
      }
      return Math.round(res * 100) / 100;
    } catch (e) {
      return Number(str) || 0;
    }
  },

  onExpField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = (e.detail.value !== undefined && e.detail.value !== null) ? e.detail.value : e.currentTarget.dataset.val;
    var update = {};
    update['expForm.' + f] = v;
    if (f === 'amount') {
      var calcVal = this._evalFormula(v);
      update.evaluatedAmountText = (calcVal > 0 && /[\+\-\*\/]/.test(String(v))) ? ('= ¥' + calcVal.toFixed(2)) : '';
    }
    this.setData(update);
  },

  saveExpense: function () {
    var self = this, ef = this.data.expForm;
    if (this.data.expenseSubmitting) return;
    var amount = this._evalFormula(ef.amount);
    // M6：isFinite 拦截 NaN/Infinity（如 1e999），金额上界 1000 万，防异常值落库
    // 修复（MOD-42）：上界与后端 expense.MAX_EXPENSE_AMOUNT（100 万）对齐——
    // 原前端放行 ≤1000 万，100万~1000万区间后端 422 且两端口径互相矛盾
    if (!isFinite(amount) || amount <= 0 || amount > 1e6) { wx.showToast({ title: '请输入有效金额（不超过100万）', icon: 'none' }); return; }
    this.setData({ expenseSubmitting: true });
    var payload = {}; Object.keys(ef).forEach(function (key) { payload[key] = ef[key]; }); payload.amount = amount;
    app.request({ url: '/expenses', method: 'POST', data: payload }).then(function () {
      self.setData({ showExpForm: false, expenseSubmitting: false, evaluatedAmountText: '' });
      wx.showToast({ title: '已记录', icon: 'success' });
      self.loadExpenses();
    }).catch(function (err) {
      self.setData({ expenseSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '保存失败,请重试', icon: 'none' });
    });
  },

  // ── 3秒 Undo 撤销后悔药 ──

  // 修复（MOD-40/41）：删除挂起提交逻辑收敛为一处——
  // ① 3 秒内连删两条：旧挂起单（A）在挂起新单（B）前必须先发出，否则 A 的
  //    DELETE 永不发出、UI 已移除但 DB 仍在（刷新「复活」）；
  // ② DELETE 失败（典型：业务日已日结锁定 409）不再静默——提示后端 detail
  //    并把该行恢复回列表，账实不背离屏（与 saveExpense/saveShare 的错误
  //    透出口径对齐）。
  _flushPendingDelete: function () {
    var self = this;
    var id = this._pendingDeleteId;
    if (!id) return;
    this._pendingDeleteId = null;
    var restore = this._restoreExpensesFn;
    this._restoreExpensesFn = null;
    // silentError：409/422 detail 由本页呈现，避免 app 层双 toast
    app.request({ url: '/expenses/' + id, method: 'DELETE', silentError: true })
      .catch(function (err) {
        var detail = err && err.body && err.body.detail;
        wx.showToast({ title: detail || '删除失败，该记录已恢复', icon: 'none', duration: 3000 });
        if (typeof restore === 'function') restore();
        self.loadExpenses();
      });
  },

  deleteExpense: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    var exps = this.data.expenses || [];
    var foundIndex = -1;
    for (var i = 0; i < exps.length; i++) {
      if (exps[i].id === id) { foundIndex = i; break; }
    }
    if (foundIndex < 0) return;
    var item = exps[foundIndex];
    var backupList = exps.slice();
    var backupTotalText = this.data.filteredExpensesTotalText;

    // 立即乐观移除并重算汇总合计
    var nextList = exps.slice();
    nextList.splice(foundIndex, 1);
    var nextTotal = 0;
    nextList.forEach(function (it) { nextTotal += Number(it.amount) || 0; });
    this.setData({ expenses: nextList, filteredExpensesTotalText: nextTotal.toFixed(2) });

    // 启动 3 秒撤销计时
    if (this._undoTimer) {
      clearInterval(this._undoTimer);
      this._undoTimer = null;
    }
    // 修复（MOD-40）：3 秒内连删两条时，先发出上一条的 DELETE 再挂起新单
    this._flushPendingDelete();
    this._pendingDeleteId = id;
    this._restoreExpensesFn = function () {
      self.setData({ expenses: backupList, filteredExpensesTotalText: backupTotalText });
    };

    this.setData({
      undoState: {
        visible: true,
        title: (item.categoryLabel || '费用') + ' ¥' + item.amountText,
        countdown: 3,
      }
    });

    var count = 3;
    this._undoTimer = setInterval(function () {
      count--;
      if (count <= 0) {
        clearInterval(self._undoTimer);
        self._undoTimer = null;
        self.setData({ 'undoState.visible': false });
        self._flushPendingDelete();
      } else {
        self.setData({ 'undoState.countdown': count });
      }
    }, 1000);
  },

  executeUndo: function () {
    if (this._undoTimer) {
      clearInterval(this._undoTimer);
      this._undoTimer = null;
    }
    if (typeof this._restoreExpensesFn === 'function') {
      this._restoreExpensesFn();
      this._restoreExpensesFn = null;
      this._pendingDeleteId = null;
      try { var haptic = require('../../utils/haptic'); haptic.medium(); } catch (e) {}
      wx.showToast({ title: '已成功撤销恢复', icon: 'success' });
    }
    this.setData({ 'undoState.visible': false });
  },

  // ── 对账小纸条规整文本复制 ──
  copyFinanceSnippet: function () {
    var todayStr = localDate();
    var rep = this.data.monthlyReport || {};
    var exps = this.data.expenses || [];
    // calcCashTotals 把该字段 setData 成字符串（totalActual.toFixed(2)），须转回数字再 toFixed
    var totalActual = Number(this.data.totalActualCash) || 0;
    var merchant = app.globalData.merchantName || '千摊小铺';
    var text = '【' + merchant + ' · 今日对账小纸条】\n' +
      '日期：' + todayStr + '\n' +
      '本月营收：¥' + (rep.revenue != null ? Number(rep.revenue).toFixed(2) : '—') + '\n' +
      '采购支出：¥' + (rep.purchase_cost != null ? Number(rep.purchase_cost).toFixed(2) : '—') + '\n' +
      '经营流水：¥' + (this.data.filteredExpensesTotalText || '0.00') + ' (共 ' + exps.length + ' 笔)\n' +
      '钱箱现金：¥' + totalActual.toFixed(2) + ' (' + (this.data.systemCashExpectedLoaded ? (this.data.cashDiscrepancy == 0 ? '账实相符' : '差额¥' + this.data.cashDiscrepancy) : '今日应收未获取，未比对') + ')\n' +
      '------------------------------\n' +
      '✅ 轧账核对完成 · 经手人：店长';
    wx.setClipboardData({
      data: text,
      success: function () {
        try { var haptic = require('../../utils/haptic'); haptic.medium(); } catch (e) {}
        wx.showToast({ title: '对账小纸条已复制，可发微信', icon: 'success' });
      }
    });
  },

  // ── 长列表悬浮回顶 ──
  onPageScroll: function (e) {
    var show = e.scrollTop > 350;
    if (show !== this.data.showBackToTop) {
      this.setData({ showBackToTop: show });
    }
  },

  scrollToTop: function () {
    wx.pageScrollTo({ scrollTop: 0, duration: 250 });
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (e) {}
  },

  // ── 月度报表 ──
  loadReport: function () {
    var self = this;
    this.setData({ reportLoading: true, reportLoaded: false, reportError: false });
    return app.request({ url: '/expenses/monthly-report', data: { month: this.data.month } }).then(function (data) {
      // 确保 expense_breakdown 是数组(WXML 直接访问 .length 需要)
      var report = data || {};
      if (!Array.isArray(report.expense_breakdown)) report.expense_breakdown = [];
      self.setData({ monthlyReport: report, reportLoading: false, reportLoaded: true, reportError: false }, function () {
        // 图表 canvas 只在月报 tab 渲染；预取场景（费用 tab）跳过绘制
        if (self.data.tab === 'report') self.drawReportChart(report);
      });
    }).catch(function () {
      self.setData({ monthlyReport: null, reportLoading: false, reportLoaded: false, reportError: true });
      wx.showToast({ title: '报表加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  // 月份切换（原 mode="date" fields="month" 原生 picker）：取日期前 7 位作为月份
  pickMonth: function () {
    var self = this;
    var cur = /^\d{4}-\d{2}$/.test(this.data.month || '') ? this.data.month + '-01' : localDate();
    ui.pickDate({ value: cur, title: '选择月份', quick: false }).then(function (v) {
      if (!v) return;
      var m = String(v).slice(0, 7);
      if (!/^\d{4}-\d{2}$/.test(m)) return;
      self.setData({ month: m });
      self.loadReport();
    });
  },

  // 月度收支横条数据（纯 CSS 渲染，替代原 canvas 柱图）
  drawReportChart: function (report) {
    var rows = [
      { name: '收入', amount: Number(report.revenue) || 0 },
      { name: '采购', amount: Number(report.purchase_cost) || 0 },
      { name: '毛利', amount: Number(report.gross_profit) || 0 },
      { name: '费用', amount: Number(report.expenses) || 0 },
      { name: '净利', amount: Number(report.net_profit) || 0 },
    ];
    var maxAbs = 0;
    rows.forEach(function (r) { maxAbs = Math.max(maxAbs, Math.abs(r.amount)); });
    if (maxAbs <= 0) maxAbs = 1;
    var bars = rows.map(function (r) {
      return {
        name: r.name,
        pct: Math.max(2, Math.round(Math.abs(r.amount) / maxAbs * 100)),
        neg: r.amount < 0,
        text: (r.amount < 0 ? '-¥' : '¥') + Math.abs(r.amount).toFixed(2),
      };
    });
    this.setData({ financeBars: bars });
  },

  // ── 发票 ──
  loadInvoices: function () {
    var self = this;
    this.setData({ invoiceLoading: true, invoicesLoaded: false, invoiceError: false });
    // 修复（MOD-104④）：请求上限提到 200（后端 le=200），并在导出 CSV 时
    // 按行数提示截断口径——归档超上限时早期发票不再静默丢失
    var invParams = this._invRange();
    invParams.limit = 200;
    return app.request({ url: '/expenses/invoices', data: invParams }).then(function (data) {
      var rows = data || [];
      self.setData({ invoices: rows, invoiceLoading: false, invoicesLoaded: true, invoiceError: false });
      if (rows.length >= 200) {
        wx.showToast({ title: '发票较多，仅显示/导出前 200 条', icon: 'none', duration: 2500 });
      }
    }).catch(function () {
      self.setData({ invoices: [], invoiceLoading: false, invoicesLoaded: false, invoiceError: true });
      wx.showToast({ title: '发票加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  // 发票周期筛选 → 起止日期（口径与费用 tab 一致）；all 返回空对象 = 不传参
  _invRange: function () {
    var today = new Date();
    var y = today.getFullYear(), m = today.getMonth();
    var period = this.data.invPeriod;
    if (period === 'current') return { start: localDate(new Date(y, m, 1)), end: localDate(today) };
    if (period === 'last') return { start: localDate(new Date(y, m - 1, 1)), end: localDate(new Date(y, m, 0)) };
    if (period === '3months') return { start: localDate(new Date(y, m - 2, 1)), end: localDate(today) };
    return {};
  },
  changeInvPeriod: function (e) {
    this.setData({ invPeriod: e.currentTarget.dataset.period });
    this.loadInvoices();
  },

  openInvForm: function () {
    this.setData({ showInvForm: true, invForm: { invoice_number: '', supplier_name: '', amount: '', invoice_date: localDate() } });
  },
  closeInvForm: function () { if (!this.data.invoiceSubmitting) this.setData({ showInvForm: false }); },
  onInvField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = e.detail.value;
    var update = {};
    update['invForm.' + f] = v;
    this.setData(update);
  },

  saveInvoice: function () {
    var self = this, inv = this.data.invForm;
    if (this.data.invoiceSubmitting) return;
    var amount = Number(inv.amount);
    // M6：isFinite 拦截 NaN/Infinity，金额上界 1000 万
    // 修复（MOD-42）：发票金额上界同步收敛到 100 万（后端 expense.py:455 同一口径）
    if (!inv.invoice_number || !inv.supplier_name || !isFinite(amount) || amount <= 0 || amount > 1e6 || !inv.invoice_date) { wx.showToast({ title: '请填写完整且有效的发票信息（金额不超过100万）', icon: 'none' }); return; }
    this.setData({ invoiceSubmitting: true });
    var payload = {}; Object.keys(inv).forEach(function (key) { payload[key] = inv[key]; }); payload.amount = amount;
    app.request({ url: '/expenses/invoices', method: 'POST', data: payload }).then(function () {
      self.setData({ showInvForm: false, invoiceSubmitting: false });
      wx.showToast({ title: '已归档', icon: 'success' });
      self.loadInvoices();
    }).catch(function (err) {
      self.setData({ invoiceSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '归档失败,请重试', icon: 'none' });
    });
  },

  // ── 支付渠道对账 ──
  loadReconciliation: function () {
    var self = this;
    this.setData({ reconLoading: true, reconError: false });
    return app.request({ url: '/reconciliation/tasks', data: Object.assign({ limit: 30 }, this._reconRange()) }).then(function (data) {
      var tasks = (data || []).map(function (item) {
        var statusText = item.status === 'balanced' ? '已平账'
          : item.status === 'resolved' ? '已处理'
            : item.status === 'exception' ? '有差异' : '待对账';
        return Object.assign({}, item, { statusText: statusText });
      });
      self.setData({ reconTasks: tasks, reconLoading: false, reconError: false, reconLoaded: true });
    }).catch(function () {
      self.setData({ reconTasks: [], reconLoading: false, reconError: true });
      wx.showToast({ title: '对账任务加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  // 对账任务周期筛选；all 返回空对象 = 不过滤
  _reconRange: function () {
    var period = this.data.reconPeriod;
    if (period === 'all') return {};
    var days = period === '7d' ? 7 : 30;
    var end = new Date();
    return { start: localDate(new Date(end.getTime() - (days - 1) * 86400000)), end: localDate(end) };
  },
  changeReconPeriod: function (e) {
    this.setData({ reconPeriod: e.currentTarget.dataset.period });
    this.loadReconciliation();
  },

  pickReconDate: function () {
    var self = this;
    ui.pickDate({ value: this.data.reconDate, title: '选择对账日期', quick: false }).then(function (v) {
      if (!v) return;
      self.setData({ reconDate: v });
    });
  },
  changeReconChannel: function (e) { this.setData({ reconChannel: e.currentTarget.dataset.channel }); },

  // 费用/发票日期（表单内原原生 picker）
  pickExpenseDate: function () {
    var self = this;
    ui.pickDate({ value: this.data.expForm.expense_date || localDate(), title: '选择费用日期', quick: false }).then(function (v) {
      if (!v) return;
      self.setData({ 'expForm.expense_date': v });
    });
  },
  pickInvoiceDate: function () {
    var self = this;
    ui.pickDate({ value: this.data.invForm.invoice_date || localDate(), title: '选择开票日期', quick: false }).then(function (v) {
      if (!v) return;
      self.setData({ 'invForm.invoice_date': v });
    });
  },

  chooseReconBill: function () {
    var self = this;
    if (this.data.reconUploading) return;
    wx.chooseMessageFile({
      count: 1,
      type: 'file',
      extension: ['csv', 'txt'],
      success: function (res) {
        var file = res.tempFiles && res.tempFiles[0];
        if (!file) return;
        if (file.size > 10 * 1024 * 1024) {
          wx.showToast({ title: '账单文件不能超过10MB', icon: 'none' });
          return;
        }
        self.uploadReconBill(file);
      },
    });
  },

  uploadReconBill: function (file) {
    var self = this;
    var url = '/reconciliation/import/' + this.data.reconDate
      + '?channel=' + this.data.reconChannel;
    this.setData({ reconUploading: true });
    app.uploadFile({
      url: url,
      filePath: file.path,
      name: 'file',
      timeout: 60000,
    }).then(function (data) {
      self.setData({
        reconUploading: false,
        reconResult: data,
        selectedReconTaskId: data.task_id,
      });
      wx.showToast({ title: data.duplicate ? '账单已导入' : '对账完成', icon: 'success' });
      self.loadReconciliation();
      self.loadReconDifferences(data.task_id);
    }).catch(function (err) {
      self.setData({ reconUploading: false });
      wx.showToast({
        title: (err.body && err.body.detail) || '账单导入失败',
        icon: 'none',
      });
    });
  },

  openReconTask: function (e) {
    var taskId = e.currentTarget.dataset.id;
    this.setData({ selectedReconTaskId: taskId, reconDifferences: [] });
    this.loadReconDifferences(taskId);
  },

  loadReconDifferences: function (taskId) {
    var self = this;
    return app.request({ url: '/reconciliation/tasks/' + taskId + '/differences' }).then(function (data) {
      self.setData({ reconDifferences: data || [] });
    }).catch(function () {
      self.setData({ reconDifferences: [] });
      wx.showToast({ title: '差异明细加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  rerunReconciliation: function (e) {
    var reconDate = e.currentTarget.dataset.date;
    var channel = e.currentTarget.dataset.channel;
    var self = this;
    app.request({
      url: '/reconciliation/run/' + reconDate + '?channel=' + channel,
      method: 'POST',
    }).then(function (data) {
      self.setData({ reconResult: data, selectedReconTaskId: data.task_id });
      self.loadReconciliation();
      self.loadReconDifferences(data.task_id);
    }).catch(function (err) {
      // R3：原「重新对账失败」无任何下一步引导，改为带后端原因 + 可操作路径的提示。
      var detail = err && err.body && (err.body.detail || err.body.message);
      ui.alert({
        title: '重新对账未完成',
        content: (detail ? String(detail) : '网络异常或服务暂时不可用') +
          '\n可点「重新对账」重试；已有结果仍可在下方「对账差异」中查看。',
        confirmText: '知道了'
      });
    });
  },

  resolveReconDifference: function (e) {
    var id = e.currentTarget.dataset.id;
    var self = this;
    ui.prompt({
      title: '处理对账差异',
      placeholder: '填写核验结果或调整说明',
      confirmText: '确定'
    }).then(function (content) {
      if (content === null) return; // 取消
      var reason = (content || '').trim();
      if (reason.length < 2) {
        wx.showToast({ title: '请填写处理说明', icon: 'none' });
        return;
      }
      app.request({
        url: '/reconciliation/differences/' + id + '/resolve',
        method: 'POST',
        data: { status: 'resolved', resolution: reason },
      }).then(function () {
        wx.showToast({ title: '已处理', icon: 'success' });
        self.loadReconDifferences(self.data.selectedReconTaskId);
        self.loadReconciliation();
      }).catch(function () {
        wx.showToast({ title: '处理失败，请检查网络后重试', icon: 'none' });
      });
    });
  },

  // ── 帮工分账（T3）：记录型对账，不写费用不动资金流 ──
  loadShares: function () {
    var self = this;
    this.setData({ sharesLoading: true, sharesLoaded: false, sharesError: false });
    return app.request({
      url: '/shares',
      data: { date: this.data.sharesDate },
    }).then(function (data) {
      var d = data || {};
      var items = (d.items || []).map(function (s) {
        var num = Number(s.amount) || 0;
        // 渲染口径：fixed → ¥xx.xx；percent → xx%（amount 存百分数数值，10 = 10%）
        s.amountText = s.basis === 'percent' ? (num % 1 === 0 ? num : num.toFixed(1)) + '%' : '¥' + num.toFixed(2);
        return s;
      });
      self.setData({
        shares: items,
        sharesTotal: Number(d.total) || 0,
        sharesCount: Number(d.count) || 0,
        // F1 口径：后端 total = 固定额合计 + 各比例分账物化金额（当日流水×比例），
        // 比例记录不再按数值原样直加——含 percent 时给合计加注防误读
        hasPercentShare: items.some(function (s) { return s.basis === 'percent'; }),
        sharesLoading: false, sharesLoaded: true, sharesError: false,
      });
    }).catch(function (err) {
      // 403：员工身份无 view_profit → 整块隐藏并移除 tab（与 onShow 预判互为兜底）
      if (err && err.statusCode === 403) {
        var fallbackTabs = self._buildTabs(false);
        self.setData({ canViewShares: false, finTabs: fallbackTabs, tab: fallbackTabs.length ? fallbackTabs[0].k : 'cashdrawer' });
        return self.loadTab();
      }
      self.setData({ shares: [], sharesLoading: false, sharesLoaded: false, sharesError: true });
      wx.showToast({ title: '分账加载失败，请检查网络后下拉刷新重试', icon: 'none' });
    });
  },

  openShareForm: function () {
    this.setData({
      showShareForm: true,
      shareForm: { staff_name: '', staff_id: null, basis: 'fixed', amount: '', note: '' },
    });
    this.loadStaffOptions();
  },
  closeShareForm: function () { if (!this.data.shareSubmitting) this.setData({ showShareForm: false }); },

  // 员工快选列表：帮工多未建档，拉取失败不影响手输姓名
  loadStaffOptions: function () {
    var self = this;
    app.request({ url: '/staff', antiDuplicate: true }).then(function (data) {
      self.setData({ staffOptions: data || [] });
    }).catch(function () { /* 快选失败静默，姓名仍可手输 */ });
  },
  // 点选员工：同时携带 staff_id 建立档案关联
  pickShareStaff: function (e) {
    var s = (this.data.staffOptions || [])[e.currentTarget.dataset.index];
    if (!s) return;
    this.setData({ 'shareForm.staff_name': s.name, 'shareForm.staff_id': s.staff_id });
  },
  // 手输姓名：解除与员工档案的关联（staff_id 只在点选时携带）
  onShareNameInput: function (e) {
    this.setData({ 'shareForm.staff_name': e.detail.value, 'shareForm.staff_id': null });
  },
  onShareField: function (e) {
    var f = e.currentTarget.dataset.field;
    // chips 点击时 e.detail.value 为空,从 dataset.val 读取（与费用表单同手法）
    var v = (e.detail.value !== undefined && e.detail.value !== null) ? e.detail.value : e.currentTarget.dataset.val;
    var update = {};
    update['shareForm.' + f] = v;
    // basis 切换时清空金额，避免「35元」被误读成「35%」
    if (f === 'basis' && v !== this.data.shareForm.basis) update['shareForm.amount'] = '';
    this.setData(update);
  },

  saveShare: function () {
    var self = this, sf = this.data.shareForm;
    if (this.data.shareSubmitting) return;
    var name = (sf.staff_name || '').trim();
    if (!name) { wx.showToast({ title: '请填写帮工姓名', icon: 'none' }); return; }
    var amount = Number(sf.amount);
    var isPercent = sf.basis === 'percent';
    // 后端口径：0 < amount ≤ 100万；percent 语义上再收敛到 ≤100
    if (!isFinite(amount) || amount <= 0 || amount > (isPercent ? 100 : 1000000)) {
      wx.showToast({ title: isPercent ? '请输入有效比例（不超过100）' : '请输入有效金额（不超过100万）', icon: 'none' });
      return;
    }
    var payload = { staff_name: name, basis: sf.basis, amount: amount };
    if (sf.staff_id) payload.staff_id = sf.staff_id;
    var note = (sf.note || '').trim();
    if (note) payload.note = note;
    this.setData({ shareSubmitting: true });
    // 409（日结锁定）/422 等：app.request 已统一弹 detail，catch 只兜网络错误
    app.request({ url: '/shares', method: 'POST', data: payload }).then(function () {
      self.setData({ showShareForm: false, shareSubmitting: false });
      wx.showToast({ title: '已记一笔分账', icon: 'success' });
      self.loadShares();
    }).catch(function (err) {
      self.setData({ shareSubmitting: false });
      if (!(err && err.body && (err.body.detail || err.body.message))) {
        wx.showToast({ title: '保存失败，请重试', icon: 'none' });
      }
    });
  },

  deleteShare: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    var target = (this.data.shares || []).filter(function (s) { return s.id === id; })[0];
    ui.danger({
      title: '删除分账',
      content: '确认删除' + (target && target.staff_name ? '「' + target.staff_name + '」的' : '这条') + '分账记录？',
      consequence: '删除后今日分账合计会少这一笔，记录不可恢复。',
      confirmText: '删除'
    }).then(function (ok) {
      if (!ok) return;
      // 删除同受日结锁约束（409 detail 由 app.request 统一透出）
      app.request({ url: '/shares/' + id, method: 'DELETE' }).then(function () {
        wx.showToast({ title: '已删除', icon: 'success' });
        self.loadShares();
      }).catch(function (err) {
        if (!(err && err.body && (err.body.detail || err.body.message))) {
          wx.showToast({ title: '删除失败，请重试', icon: 'none' });
        }
      });
    });
  },
});
