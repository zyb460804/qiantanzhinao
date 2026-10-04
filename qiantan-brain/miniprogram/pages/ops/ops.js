/** 经营管理 — 报损/临期清货/客户赊账/数据导出 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],

  data: {
    skin: '', tab: 'waste', loading: false, submitting: false,
    loadError: false, wasteError: false, clearanceError: false, customersError: false,
    // 报损
    wasteReasons: [], wasteForm: { product_id: '', product_name: '', quantity: '', reason: '腐烂', notes: '' },
    products: [], showWasteForm: false, wasteRecords: [], wasteSubmitting: false,
    // 临期
    clearanceItems: [], clearanceHours: 24,
    // 客户
    customers: [], filteredCustomers: [], showCustomerLedger: false, customerLedger: null, ledgerName: '',
    customerSearch: '',
    showRepayForm: false, repayForm: { customer_name: '', amount: '' }, repaySubmitting: false,
    // 导出
    exportStart: '', exportEnd: '', exporting: false,
  },

  onLoad: function (options) {
    // 允许外部页面带 ?tab=clearance 直接跳到指定模块
    var valid = { waste: 1, clearance: 1, customers: 1, export: 1 };
    if (options && options.tab && valid[options.tab]) {
      this.setData({ tab: options.tab });
      // 显式带 ?tab=waste 深链进来（如首页「报损」大按钮）说明用户此刻就要记一笔，
      // 商品列表加载完成后自动弹出表单，省掉再点一次「+ 记录」。默认进入不弹。
      if (options.tab === 'waste') this._autoOpenWaste = true;
    }
  },

  onShow: function () {
    this.applySkinPrefixed(app.resolveSkin());
    // onShow 在页面间来回切换时会被频繁触发；若距上次加载不足 30s，跳过重复请求，
    // 避免弱网下切 tab 反复拉数据。下拉刷新/主动操作不受此限制。
    var now = Date.now();
    if (!this._lastFullLoadAt || now - this._lastFullLoadAt > 30000) {
      this._lastFullLoadAt = now;
      this.loadAll();
    }
  },

  switchTab: function (e) {
    var t = e.currentTarget.dataset.tab;
    this.setData({ tab: t });
    // 切 tab 时只在距上次加载该模块超过 30s 才重新拉，避免每次切换都全量并发。
    var now = Date.now();
    this._tabLoadAt = this._tabLoadAt || {};
    if (now - (this._tabLoadAt[t] || 0) > 30000) {
      this._tabLoadAt[t] = now;
      if (t === 'waste') { this.setData({ loadError: false, wasteError: false }); this.loadWasteReasons(); this.loadWasteRecords(); this.loadProducts(); }
      else if (t === 'clearance') { this.setData({ loadError: false, clearanceError: false }); this.loadClearance(); }
      else if (t === 'customers') { this.setData({ loadError: false, customersError: false }); this.loadCustomers(); }
    }
  },

  loadAll: function () {
    // 返回 Promise，供 onPullDownRefresh 等待全部模块加载完成后再收起刷新动画
    var now = Date.now();
    this._tabLoadAt = this._tabLoadAt || {};
    this._tabLoadAt.waste = now;
    this._tabLoadAt.clearance = now;
    this._tabLoadAt.customers = now;
    this.setData({ loadError: false, wasteError: false, clearanceError: false, customersError: false });
    return Promise.all([
      this.loadWasteReasons(),
      this.loadWasteRecords(),
      this.loadProducts(),
      this.loadClearance(),
      this.loadCustomers(),
    ]);
  },

  onPullDownRefresh: function () {
    // 下拉刷新强制清空时间戳并重新加载全部模块；等待全部完成后再收起动画。
    this._lastFullLoadAt = 0;
    this._tabLoadAt = {};
    this.loadAll().then(function () { wx.stopPullDownRefresh(); })
      .catch(function () { wx.stopPullDownRefresh(); });
  },

  // ── 报损 ──
  loadWasteReasons: function () {
    var self = this;
    return app.request({ url: '/ops/waste-reasons' }).then(function (data) {
      self.setData({ wasteReasons: data || [] });
    }).catch(function () {
      // fallback 必须与后端 WASTE_REASONS 字典保持一致，否则用户选了
      // 不在白名单的原因（如"过期"/"破损"），后端会以 400 拒绝。
      self.setData({ wasteReasons: ['腐烂', '碰伤', '脱水', '过熟', '顾客挑拣损坏', '试吃', '赠送', '称重误差', '盘点差异', '供应商质量问题', '冷柜故障', '临期未售完', '其他'] });
    });
  },
  loadProducts: function () {
    var self = this;
    this.setData({ wasteError: false, loadError: false });
    return app.request({ url: '/inventory/current' }).then(function (data) {
      var products = (data || []).map(function (x) {
        var qty = Number(x.current_qty != null ? x.current_qty : x.total_qty) || 0;
        var normalized = {};
        Object.keys(x).forEach(function (key) { normalized[key] = x[key]; });
        normalized.current_qty = qty;
        return normalized;
      }).filter(function (x) { return x.current_qty > 0; });
      self.setData({ products: products });
      // 深链 ?tab=waste 首次进入：商品就绪即弹表单（表单内选商品依赖该列表）
      if (self._autoOpenWaste) {
        self._autoOpenWaste = false;
        self.openWasteForm();
      }
    }).catch(function () {
      self._autoOpenWaste = false; // 加载失败不自动弹，避免空表单；用户可手动「+ 记录」重试
      self.setData({ products: [], wasteError: true, loadError: true });
      wx.showToast({ title: '库存数据加载失败', icon: 'none' });
    });
  },
  loadWasteRecords: function () {
    var self = this;
    this.setData({ wasteError: false, loadError: false });
    return app.request({ url: '/ops/waste?limit=20' }).then(function (data) {
      // QA2-16：后端 quantity 为负数，模板里已带「-」前缀，直拼会出现「--1斤」双负号。
      // 统一在渲染前取绝对值，负号只由模板提供一份。
      var records = (data || []).map(function (r) {
        r.quantity_display = Math.abs(Number(r.quantity) || 0);
        return r;
      });
      self.setData({ wasteRecords: records });
    }).catch(function () { self.setData({ wasteRecords: [], wasteError: true, loadError: true }); wx.showToast({ title: '报损记录加载失败', icon: 'none' }); });
  },

  openWasteForm: function () { this.setData({ showWasteForm: true, wasteForm: { product_id: '', product_name: '', quantity: '', reason: '腐烂', notes: '' } }); },
  closeWasteForm: function () { if (!this.data.wasteSubmitting) this.setData({ showWasteForm: false }); },
  // 弹窗内容区域阻止 tap 冒泡，避免点击输入框时触发遮罩关闭。
  stopMaskTap: function () {},
  pickWasteProduct: function (e) {
    var idx = e.currentTarget.dataset.index;
    var p = this.data.products[idx];
    this.setData({ 'wasteForm.product_id': p.product_id, 'wasteForm.product_name': p.sku_name || p.product_name });
  },
  onWasteField: function (e) { var f = e.currentTarget.dataset.field; var d = {}; d['wasteForm.' + f] = e.detail.value; this.setData(d); },
  pickWasteReason: function (e) { this.setData({ 'wasteForm.reason': e.currentTarget.dataset.reason }); },

  submitWaste: function () {
    var self = this, wf = this.data.wasteForm;
    if (this.data.wasteSubmitting) return;
    var quantity = Number(wf.quantity);
    if (!wf.product_id || !quantity || quantity <= 0) { wx.showToast({ title: '请选择商品和数量', icon: 'none' }); return; }
    var product = this.data.products.find(function (p) { return String(p.product_id) === String(wf.product_id); });
    if (!product) { wx.showToast({ title: '商品库存已变化，请重新选择', icon: 'none' }); this.loadProducts(); return; }
    if (quantity > Number(product.current_qty || 0)) { wx.showToast({ title: '报损数量不能超过当前库存', icon: 'none' }); return; }
    this.setData({ wasteSubmitting: true });
    app.request({ url: '/ops/waste', method: 'POST', data: { product_id: wf.product_id, sku_id: product.sku_id || null, quantity: quantity, unit: product.unit || '斤', reason: wf.reason, notes: wf.notes } })
      .then(function () {
        self.setData({ showWasteForm: false, wasteSubmitting: false });
        wx.showToast({ title: '已记录报损', icon: 'success' });
        self.loadWasteRecords(); self.loadProducts();
      })
      .catch(function (err) {
        self.setData({ wasteSubmitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '记录失败', icon: 'none' });
      });
  },

  // ── 临期 ──
  loadClearance: function () {
    var self = this;
    this.setData({ clearanceError: false, loadError: false });
    return app.request({ url: '/ops/expiry/clearance?within_hours=' + this.data.clearanceHours }).then(function (data) {
      self.setData({ clearanceItems: (data && data.items) || [] });
    }).catch(function () { self.setData({ clearanceItems: [], clearanceError: true, loadError: true }); wx.showToast({ title: '临期商品加载失败', icon: 'none' }); });
  },
  changeClearanceHours: function (e) { this.setData({ clearanceHours: Number(e.currentTarget.dataset.h) }); this.loadClearance(); },

  quickDiscount: function (e) {
    var item = this.data.clearanceItems[e.currentTarget.dataset.index];
    if (!item || this.data.submitting) return;
    var self = this;
    wx.showModal({
      title: '修改售价', editable: true,
      placeholderText: '输入新售价',
      content: item.suggested_price ? Number(item.suggested_price).toFixed(2) : '',
      success: function (res) {
        if (res.confirm && res.content) {
          var newPrice = parseFloat(res.content);
          if (isNaN(newPrice) || newPrice <= 0) { wx.showToast({ title: '请输入有效价格', icon: 'none' }); return; }
          self.setData({ submitting: true });
          app.request({
            url: '/ops/expiry/clearance/' + item.batch_id + '/promotion',
            method: 'POST',
            data: {
              promotion_price: newPrice,
              start_at: new Date().toISOString(),
              end_at: item.expiry_date,
            },
          }).then(function () {
            self.setData({ submitting: false });
            wx.showToast({ title: '已设置该批次促销 ¥' + newPrice.toFixed(2), icon: 'success' });
            self.loadClearance();
          }).catch(function () {
            self.setData({ submitting: false });
            wx.showToast({ title: '改价失败，请重试', icon: 'none' });
          });
        }
      },
    });
  },

  // ── 客户 ──
  loadCustomers: function () {
    var self = this;
    this.setData({ customersError: false, loadError: false });
    return app.request({ url: '/ops/customers' }).then(function (data) {
      var list = data || [];
      // T1 欠款催收：逾期（is_overdue）整组置顶，组内保持后端原序（稳定拼接，不依赖 sort 稳定性）
      var overdue = list.filter(function (c) { return !!c.is_overdue; });
      var normal = list.filter(function (c) { return !c.is_overdue; });
      var sorted = overdue.concat(normal);
      self.setData({ customers: sorted, filteredCustomers: sorted });
    }).catch(function () { self.setData({ customers: [], filteredCustomers: [], customersError: true, loadError: true }); wx.showToast({ title: '客户账款加载失败', icon: 'none' }); });
  },

  // T1 催款转发卡：右上角菜单转发走默认文案；行内「催一催」按钮（open-type=share）
  // 触发时从 res.target.dataset 取该行客户名与欠款额构造人工催款卡。
  // path 落回首页带 remind=1，首页不做事（纯人工催款，不进小程序内闭环）。
  onShareAppMessage: function (res) {
    var fallback = { title: '千摊智脑 · 摊主经营好帮手', path: '/pages/index/index' };
    if (!res || res.from !== 'button') return fallback;
    var d = (res.target && res.target.dataset) || {};
    if (!d.name) return fallback;
    var amount = Number(d.amount) || 0;
    // 整数直显，带角分保留两位（358 → "358"，358.5 → "358.50"）
    var yuan = amount % 1 === 0 ? String(amount) : amount.toFixed(2);
    return {
      title: d.name + '：您在摊位还有 ' + yuan + ' 元没结哦',
      path: '/pages/index/index?remind=1',
    };
  },
  onCustomerSearch: function (e) {
    var kw = (e.detail.value || '').trim().toLowerCase();
    var filtered = kw ? this.data.customers.filter(function (c) {
      return (c.customer_name || '').toLowerCase().indexOf(kw) >= 0;
    }) : this.data.customers;
    this.setData({ customerSearch: e.detail.value, filteredCustomers: filtered });
  },

  viewCustomerLedger: function (e) {
    var name = e.currentTarget.dataset.name, self = this;
    wx.showLoading({ title: '加载中...' });
    app.request({ url: '/ops/customers/' + encodeURIComponent(name) + '/ledger' }).then(function (data) {
      wx.hideLoading();
      self.setData({ showCustomerLedger: true, customerLedger: data, ledgerName: name });
    }).catch(function (err) {
      wx.hideLoading();
      wx.showToast({ title: (err.body && err.body.detail) || '明细加载失败', icon: 'none' });
    });
  },
  closeLedger: function () { this.setData({ showCustomerLedger: false }); },

  openRepay: function (e) {
    this.setData({ showRepayForm: true, repayForm: { customer_name: e.currentTarget.dataset.name, amount: '' } });
  },
  closeRepay: function () { if (!this.data.repaySubmitting) this.setData({ showRepayForm: false }); },
  onRepayField: function (e) { var f = e.currentTarget.dataset.field; var d = {}; d['repayForm.' + f] = e.detail.value; this.setData(d); },
  submitRepay: function () {
    var self = this, rf = this.data.repayForm;
    if (this.data.repaySubmitting) return;
    var amount = Number(rf.amount);
    if (!isFinite(amount) || amount <= 0) { wx.showToast({ title: '请输入有效金额', icon: 'none' }); return; }
    var customer = (this.data.customers || []).find(function (c) { return c.customer_name === rf.customer_name; });
    if (customer && amount > Number(customer.balance || 0)) { wx.showToast({ title: '回款金额不能超过当前欠款', icon: 'none' }); return; }
    this.setData({ repaySubmitting: true });
    app.request({ url: '/ops/customers/repay', method: 'POST', data: { customer_name: rf.customer_name, amount: amount } })
      .then(function () {
        self.setData({ showRepayForm: false, repaySubmitting: false });
        wx.showToast({ title: '回款已记录', icon: 'success' }); self.loadCustomers();
      }).catch(function (err) {
        self.setData({ repaySubmitting: false });
        wx.showToast({ title: (err.body && err.body.detail) || '回款记录失败', icon: 'none' });
      });
  },

  // ── 导出 ──
  onExportDate: function (e) { var f = e.currentTarget.dataset.field; var v = e.detail.value; var d = {}; d[f] = v; this.setData(d); },

  // 把 CSV 字符串写到用户目录并拉起分享。后端导出端点统一返回
  // {code:0, data:{rows:[...], csv:'...', filename:'...'}}，前端不再二次拼 CSV，
  // 避免"前端拼一次 + 后端拼一次"的双重生成问题。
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

  // 本地兜底：当后端导出端点异常、或需要用页面内已加载的数据导出时使用。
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

  doExport: function (e) {
    var type = e.currentTarget.dataset.type;
    var self = this;
    if (this.data.exporting) return;
    var now = new Date();
    var pad = function (n) { return n < 10 ? '0' + n : String(n); };
    var today = now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate());
    var start = this.data.exportStart || today;
    var end = this.data.exportEnd || today;
    var datePattern = /^\d{4}-\d{2}-\d{2}$/;
    if (!datePattern.test(start) || !datePattern.test(end)) { wx.showToast({ title: '日期格式应为 YYYY-MM-DD', icon: 'none' }); return; }
    if (start > end) { wx.showToast({ title: '开始日期不能晚于结束日期', icon: 'none' }); return; }
    var url;

    // 往来账：后端 /ops/export/accounts 同时返回供应商应付 + 客户应收，比只导出
    // 页面本地 customers 数据更完整（修正此前"后端无独立端点"的错误注释）。
    if (type === 'sales') {
      url = '/ops/export/sales?start_date=' + start + '&end_date=' + end;
    } else if (type === 'waste') {
      url = '/ops/export/waste?start_date=' + start + '&end_date=' + end;
    } else if (type === 'inventory') {
      url = '/ops/export/inventory';
    } else if (type === 'accounts') {
      url = '/ops/export/accounts';
    } else {
      wx.showToast({ title: '不支持的导出类型', icon: 'none' }); return;
    }

    this.setData({ exporting: true });
    wx.showLoading({ title: '生成中...' });
    app.request({ url: url }).then(function (data) {
      wx.hideLoading();
      self.setData({ exporting: false });
      // 后端返回 {rows, csv, filename}，优先用后端生成的 csv 直接落盘分享。
      if (data && data.csv) {
        var rowCount = Array.isArray(data.rows) ? data.rows.length : 0;
        if (rowCount === 0) { wx.showToast({ title: '暂无数据可导出', icon: 'none' }); return; }
        self._shareCsv(type, data.csv, data.filename || (type + '.csv'), rowCount);
      } else {
        // 兜底：后端若只给了 rows，前端再拼 CSV。
        var rows = Array.isArray(data) ? data : (data && data.rows ? data.rows : []);
        self._exportCSV(type, rows);
      }
    }).catch(function (err) {
      wx.hideLoading();
      self.setData({ exporting: false });
      wx.showToast({ title: (err && err.body && (err.body.detail || err.body.message)) || '导出失败，请稍后重试', icon: 'none' });
    });
  },
});
