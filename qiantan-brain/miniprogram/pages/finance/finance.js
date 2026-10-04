/** 财务 v3.2 — 费用、月报、发票与支付渠道对账 */
var app = getApp();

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
    // 费用
    expenses: [], showExpForm: false,
    expForm: { category: 'rent', amount: '', description: '', expense_date: '', payment_method: 'cash' },
    expFilterPeriod: 'current', expFilterCategory: 'all',
    // 月报
    month: localMonth(), monthlyReport: null, reportLoading: false,
    financeBars: [],
    // 发票
    invoices: [], showInvForm: false, expenseSubmitting: false, invoiceSubmitting: false,
    invForm: { invoice_number: '', supplier_name: '', amount: '', invoice_date: '' },
    // 支付对账
    reconDate: localDate(), reconChannel: 'wechat', reconLoading: false, reconUploading: false,
    reconTasks: [], reconResult: null, reconDifferences: [], selectedReconTaskId: '',
    // 帮工分账（T3）：权限 view_profit（owner/manager），无权限整块隐藏
    // finTabs 预置全量避免首帧闪空，onShow 按身份重建
    finTabs: [
      { k: 'expenses', l: '费用' }, { k: 'report', l: '月报' }, { k: 'invoices', l: '发票' },
      { k: 'recon', l: '对账' }, { k: 'shares', l: '分账' }, { k: 'export', l: '导出' },
    ],
    canViewShares: true,
    sharesDate: localDate(), shares: [], sharesTotal: 0, sharesCount: 0, hasPercentShare: false,
    sharesLoading: false, sharesLoaded: false, sharesError: false,
    showShareForm: false, shareSubmitting: false, staffOptions: [],
    shareForm: { staff_name: '', staff_id: null, basis: 'fixed', amount: '', note: '' },
  },

  onShow: function () {
    var skin = app.resolveSkin();
    // 分账权限：owner 全权；员工身份按 currentStaff.permissions 判 view_profit
    var canShares = app.hasPermission('view_profit');
    var patch = {
      skin: 'skin-' + skin, skinLabel: app.getSkinLabel(skin), month: this.data.month || localMonth(),
      canViewShares: canShares, finTabs: this._buildTabs(canShares), sharesDate: localDate(),
    };
    // 身份切换后权限被收回时，停在分账 tab 会看到空白 → 回退费用
    if (!canShares && this.data.tab === 'shares') patch.tab = 'expenses';
    this.setData(patch);
    this.loadTab();
  },

  // 财务 tab 列表按权限构建：无 view_profit 时不出现「分账」入口
  _buildTabs: function (canShares) {
    var tabs = [
      { k: 'expenses', l: '费用' }, { k: 'report', l: '月报' }, { k: 'invoices', l: '发票' },
      { k: 'recon', l: '对账' },
    ];
    if (canShares) tabs.push({ k: 'shares', l: '分账' });
    tabs.push({ k: 'export', l: '导出' });
    return tabs;
  },

  switchTab: function (e) {
    this.setData({ tab: e.currentTarget.dataset.tab });
    this.loadTab();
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
          fail: function (err) { if (!(err && err.errMsg && err.errMsg.indexOf('cancel') >= 0)) wx.showToast({ title: '文件分享失败', icon: 'none' }); },
        });
      },
      fail: function () { wx.showToast({ title: '文件写入失败', icon: 'none' }); },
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
    this._exportCSV(type, rows);
  },

  // 按当前 Tab 加载数据(原 loadAll,改名避免误解为"加载全部")
  loadTab: function () {
    if (this.data.tab === 'expenses') this.loadExpenses();
    else if (this.data.tab === 'report') this.loadReport();
    else if (this.data.tab === 'invoices') this.loadInvoices();
    else if (this.data.tab === 'recon') this.loadReconciliation();
    else if (this.data.tab === 'shares') this.loadShares();
  },

  // ── 费用 ──
  loadExpenses: function () {
    var self = this, today = new Date();
    var year = today.getFullYear();
    var month = today.getMonth();
    var start;
    var end;
    var period = this.data.expFilterPeriod;
    if (period === 'last') {
      start = new Date(year, month - 1, 1);
      end = new Date(year, month, 0);
    } else if (period === '3months') {
      start = new Date(year, month - 2, 1);
      end = today;
    } else {
      start = new Date(year, month, 1);
      end = today;
    }

    this.setData({ loading: true, expensesLoaded: false, loadError: false });
    app.request({
      url: '/expenses',
      data: { start: localDate(start), end: localDate(end) },
    }).then(function (data) {
      var list = data || [];
      var cat = self.data.expFilterCategory;
      if (cat !== 'all') list = list.filter(function (e) { return e.category === cat; });
      self.setData({ expenses: list, loading: false, expensesLoaded: true, loadError: false });
    }).catch(function () {
      self.setData({ expenses: [], loading: false, expensesLoaded: false, loadError: true });
      wx.showToast({ title: '费用加载失败', icon: 'none' });
    });
  },

  changeExpPeriod: function (e) { this.setData({ expFilterPeriod: e.currentTarget.dataset.period }); this.loadExpenses(); },
  changeExpCat: function (e) { this.setData({ expFilterCategory: e.currentTarget.dataset.cat }); this.loadExpenses(); },

  openExpForm: function () {
    this.setData({ showExpForm: true, expForm: { category: 'rent', amount: '', description: '', expense_date: localDate(), payment_method: 'cash' } });
  },
  closeExpForm: function () { if (!this.data.expenseSubmitting) this.setData({ showExpForm: false }); },
  // 阻止弹窗内部点击冒泡到遮罩层，保证金额等输入框保持焦点。
  stopMaskTap: function () {},
  onExpField: function (e) {
    var f = e.currentTarget.dataset.field;
    // type-chip 点击时 e.detail.value 为 undefined,从 dataset.val 读取
    var v = (e.detail.value !== undefined && e.detail.value !== null) ? e.detail.value : e.currentTarget.dataset.val;
    var update = {};
    update['expForm.' + f] = v;
    this.setData(update);
  },

  saveExpense: function () {
    var self = this, ef = this.data.expForm;
    if (this.data.expenseSubmitting) return;
    var amount = Number(ef.amount);
    // M6：isFinite 拦截 NaN/Infinity（如 1e999），金额上界 1000 万，防异常值落库
    if (!isFinite(amount) || amount <= 0 || amount > 1e7) { wx.showToast({ title: '请输入有效金额（不超过1000万）', icon: 'none' }); return; }
    this.setData({ expenseSubmitting: true });
    var payload = {}; Object.keys(ef).forEach(function (key) { payload[key] = ef[key]; }); payload.amount = amount;
    app.request({ url: '/expenses', method: 'POST', data: payload }).then(function () {
      self.setData({ showExpForm: false, expenseSubmitting: false });
      wx.showToast({ title: '已记录', icon: 'success' });
      self.loadExpenses();
    }).catch(function (err) {
      self.setData({ expenseSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '保存失败,请重试', icon: 'none' });
    });
  },

  deleteExpense: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    if (this.data.submitting) return;
    wx.showModal({
      title: '删除费用', content: '确认删除？',
      success: function (r) {
        if (!r.confirm) return;
        self.setData({ submitting: true });
        app.request({ url: '/expenses/' + id, method: 'DELETE' }).then(function () {
          self.setData({ submitting: false });
          wx.showToast({ title: '已删除', icon: 'success' });
          self.loadExpenses();
        }).catch(function () { self.setData({ submitting: false }); wx.showToast({ title: '删除失败', icon: 'none' }); });
      },
    });
  },

  // ── 月度报表 ──
  loadReport: function () {
    var self = this;
    this.setData({ reportLoading: true, reportLoaded: false, loadError: false });
    app.request({ url: '/expenses/monthly-report', data: { month: this.data.month } }).then(function (data) {
      // 确保 expense_breakdown 是数组(WXML 直接访问 .length 需要)
      var report = data || {};
      if (!Array.isArray(report.expense_breakdown)) report.expense_breakdown = [];
      self.setData({ monthlyReport: report, reportLoading: false, reportLoaded: true, loadError: false }, function () {
        // setData 回调中绘制图表,确保 Canvas DOM 已就绪
        self.drawReportChart(report);
      });
    }).catch(function () {
      self.setData({ monthlyReport: null, reportLoading: false, reportLoaded: false, loadError: true });
      wx.showToast({ title: '报表加载失败', icon: 'none' });
    });
  },

  changeMonth: function (e) {
    this.setData({ month: e.detail.value });
    this.loadReport();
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
    this.setData({ invoiceLoading: true, invoicesLoaded: false, loadError: false });
    app.request({ url: '/expenses/invoices' }).then(function (data) {
      self.setData({ invoices: data || [], invoiceLoading: false, invoicesLoaded: true, loadError: false });
    }).catch(function () {
      self.setData({ invoices: [], invoiceLoading: false, invoicesLoaded: false, loadError: true });
      wx.showToast({ title: '发票加载失败', icon: 'none' });
    });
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
    if (!inv.invoice_number || !inv.supplier_name || !isFinite(amount) || amount <= 0 || amount > 1e7 || !inv.invoice_date) { wx.showToast({ title: '请填写完整且有效的发票信息', icon: 'none' }); return; }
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
    this.setData({ reconLoading: true, loadError: false });
    app.request({ url: '/reconciliation/tasks', data: { limit: 30 } }).then(function (data) {
      var tasks = (data || []).map(function (item) {
        var statusText = item.status === 'balanced' ? '已平账'
          : item.status === 'resolved' ? '已处理'
            : item.status === 'exception' ? '有差异' : '待对账';
        return Object.assign({}, item, { statusText: statusText });
      });
      self.setData({ reconTasks: tasks, reconLoading: false, loadError: false });
    }).catch(function () {
      self.setData({ reconTasks: [], reconLoading: false, loadError: true });
      wx.showToast({ title: '对账任务加载失败', icon: 'none' });
    });
  },

  changeReconDate: function (e) { this.setData({ reconDate: e.detail.value }); },
  changeReconChannel: function (e) { this.setData({ reconChannel: e.currentTarget.dataset.channel }); },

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
    app.request({ url: '/reconciliation/tasks/' + taskId + '/differences' }).then(function (data) {
      self.setData({ reconDifferences: data || [] });
    }).catch(function () {
      self.setData({ reconDifferences: [] });
      wx.showToast({ title: '差异明细加载失败', icon: 'none' });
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
    }).catch(function () {
      wx.showToast({ title: '重新对账失败', icon: 'none' });
    });
  },

  resolveReconDifference: function (e) {
    var id = e.currentTarget.dataset.id;
    var self = this;
    wx.showModal({
      title: '处理对账差异',
      editable: true,
      placeholderText: '填写核验结果或调整说明',
      success: function (res) {
        var reason = (res.content || '').trim();
        if (!res.confirm) return;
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
          wx.showToast({ title: '处理失败', icon: 'none' });
        });
      },
    });
  },

  // ── 帮工分账（T3）：记录型对账，不写费用不动资金流 ──
  loadShares: function () {
    var self = this;
    this.setData({ sharesLoading: true, sharesLoaded: false, sharesError: false });
    app.request({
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
        // 后端 total 为 sum(amount) 原样直加：含 percent 记录时给合计加注，防误读
        hasPercentShare: items.some(function (s) { return s.basis === 'percent'; }),
        sharesLoading: false, sharesLoaded: true, sharesError: false,
      });
    }).catch(function (err) {
      // 403：员工身份无 view_profit → 整块隐藏并移除 tab（与 onShow 预判互为兜底）
      if (err && err.statusCode === 403) {
        self.setData({ canViewShares: false, finTabs: self._buildTabs(false), tab: 'expenses' });
        self.loadTab();
        return;
      }
      self.setData({ shares: [], sharesLoading: false, sharesLoaded: false, sharesError: true });
      wx.showToast({ title: '分账加载失败', icon: 'none' });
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
    wx.showModal({
      title: '删除分账', content: '确认删除这条分账记录？',
      success: function (r) {
        if (!r.confirm) return;
        // 删除同受日结锁约束（409 detail 由 app.request 统一透出）
        app.request({ url: '/shares/' + id, method: 'DELETE' }).then(function () {
          wx.showToast({ title: '已删除', icon: 'success' });
          self.loadShares();
        }).catch(function (err) {
          if (!(err && err.body && (err.body.detail || err.body.message))) {
            wx.showToast({ title: '删除失败，请重试', icon: 'none' });
          }
        });
      },
    });
  },
});
