/** 员工管理 — 添加/编辑/停用/角色权限
 *
 *  标签映射逻辑在 WXML 的 WXS 模块中，此处仅处理数据与交互。
 */
var app = getApp();
var ui = require('../../utils/ui');
var PermissionGate = require('../../utils/permission-gate');
var fmt = require('../../utils/format');

function pad(n) { return n < 10 ? '0' + n : String(n); }

/** 角色中文标签映射（与后端 ROLE_PERMISSIONS key 对应）。
 * 后端 /staff/roles 返回角色清单后，roleOptions 会动态生成；
 * 此处仅作为角色中文显示的兜底来源，避免 WXML picker 拿不到标签。
 * 不含 'market_admin'：单摊贩业务上下文不该出现该角色（参见审计 P1-添加员工）。
 */
var ROLE_LABELS = {
  owner: '摊主', manager: '经理', cashier: '收银员',
  purchaser: '采购员', stocker: '理货员', market_admin: '市场管理'
};
/** 摊贩员工表单可选的角色（剔除 owner 仅自用、market_admin 与单摊贩业务无关） */
var FORM_ROLES = ['manager', 'cashier', 'purchaser', 'stocker'];
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],

  stopMaskTap: function () {},

  /** 写操作失败反馈（N5）：app.request 仅对业务错误/5xx/422/402/429 弹 toast，
   *  网络错误、401 会话过期、403 无权限（无 msg）都不弹——此处补齐可操作引导，
   *  避免摊主点了「恢复/停用/保存」后零反馈、不知下一步。 */
  _writeFail: function (err, action) {
    var t = err && err.type;
    if (t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login') return; // 已跳登录，不重复弹
    var detail = err && err.body && (err.body.detail || err.body.message);
    if (t === 'business_error' || t === 'server_error' || t === 'not_found' || detail) return; // 请求层已弹后端原因
    var msg = t === 'network_error'
      ? '网络异常，' + action + '未生效，请检查网络后重试'
      : (err && err.statusCode === 403 ? '当前身份无此权限' : action + '失败，请重试');
    wx.showToast({ title: String(msg), icon: 'none' });
  },

  data: {
    skinClass: '', loading: true, loadError: false,
    staffList: [], roles: [],
    // 交接班对账快照（调研新增）
    shiftDate: '', shiftChannels: [], shiftReceived: 0, shiftRefund: 0,
    shiftNet: 0, shiftReceivedText: '0.00', shiftRefundText: '0.00', shiftNetText: '0.00', shiftOrders: {}, shiftEmpty: true,
    // 停用员工列表（后端 ?include_inactive=true 返回 is_active=false 的员工）
    inactiveList: [], showInactive: false, loadingInactive: false, inactiveCount: 0,
    // 表单可选角色：动态从后端 /staff/roles 派生，剔除 market_admin
    roleOptions: [], roleOptionsReady: false,
    formVisible: false, formMode: 'create', formStaffId: '',
    form: { name: '', phone: '', role: 'cashier', pin_code: '' },
    // 编辑模式下显式标记"清空已有 PIN"（区别于"不修改 PIN"）
    formPinCleared: false,
    formSubmitting: false,
    expandedId: '',

    showHandoverModal: false,
    handoverSummaryText: '',
  },

  // 修复（MOD-17）：交割单改用 /ops/shift-summary 真实收款数据生成。
  // 原实现输出写死的「48 笔 / ¥1,248.50 / 现金实点 ¥785.50 / 老王阿芳」虚构
  // 交割单，同页上方已加载的真实 shift-summary 完全不用——摊主据此对账必错。
  openHandoverModal: function () {
    try { var haptic = require('../../utils/haptic'); haptic.selection(); } catch (e) {}
    var d = this.data;
    if (!d.shiftChannels || !d.shiftChannels.length) {
      wx.showToast({ title: '今日暂无收款记录，无法生成交割单', icon: 'none' });
      return;
    }
    var now = new Date();
    var timeStr = now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate()) +
      ' ' + pad(now.getHours()) + ':' + pad(now.getMinutes()) + ':' + pad(now.getSeconds());
    var merchant = (app.globalData && app.globalData.merchantName) || '千摊智脑生鲜摊';

    var text = '【' + merchant + ' · 交接班对账交割单】\n' +
      '交接时间：' + timeStr + '\n' +
      '业务日期：' + d.shiftDate + '\n' +
      '--------------------------------\n';
    d.shiftChannels.forEach(function (c) {
      text += '• ' + c.label + '：¥' + fmt.money(c.amount) + '（' + c.count + ' 笔）' +
        (c.refunded > 0 ? '，退款 ¥' + fmt.money(c.refunded) : '') + '\n';
    });
    text += '--------------------------------\n' +
      '• 收款合计：¥' + fmt.money(d.shiftReceived) + '\n' +
      (d.shiftRefund > 0 ? '• 退款合计：¥' + fmt.money(d.shiftRefund) + '\n' : '') +
      '• 实收净额：¥' + fmt.money(d.shiftNet) + '\n' +
      '• 挂单 ' + (d.shiftOrders.held || 0) + ' 笔 · 赊账 ' + (d.shiftOrders.credit || 0) + ' 笔 · 退款单 ' + (d.shiftOrders.refunded || 0) + ' 笔\n' +
      '--------------------------------\n' +
      '现金实点请当面清点核对后填写，系统数字为收款流水口径。';

    this.setData({
      showHandoverModal: true,
      handoverSummaryText: text
    });
  },

  closeHandoverModal: function () {
    this.setData({ showHandoverModal: false });
  },

  confirmHandover: function () {
    var self = this;
    try { var haptic = require('../../utils/haptic'); haptic.success(); } catch (e) {}
    wx.setClipboardData({
      data: this.data.handoverSummaryText,
      success: function () {
        wx.showToast({ title: '交接单已复制发团队', icon: 'success' });
        self.setData({ showHandoverModal: false });
      }
    });
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);
    this._staffBusy = false; // N5：请求在途时卸载，释放写操作锁

  },


  onLoad: function () {
    this.applySkinClass(app.resolveSkin());
  },

  onShow: function () {
    if (!PermissionGate.guard('manage_staff')) return;
    this.applySkinClass(app.resolveSkin());
    this.loadAll();
    this.loadShiftSummary();
    // 已停用列表拉一次用于概览卡计数（列表本身仍按需展开）
    this.loadInactive();
  },

  /** 交接班对账快照（调研新增：帮工收摊/换班时核对现金箱与扫码台账） */
  loadShiftSummary: function () {
    var self = this;
    app.request({ url: '/ops/shift-summary' })
      .then(function (d) {
        var chans = ((d && d.channels) || []).map(function (c) {
          return Object.assign({}, c, { amountText: fmt.money(Number(c.amount) || 0) });
        });
        var total = Number(d && d.received_total) || 0;
        var refund = Number(d && d.refund_total) || 0;
        var net = Number(d && d.net_total) || 0;
        self.setData({
          shiftDate: (d && d.date) || '',
          shiftChannels: chans,
          shiftReceived: total,
          shiftRefund: refund,
          shiftNet: net,
          shiftReceivedText: fmt.money(total),
          shiftRefundText: fmt.money(refund),
          shiftNetText: fmt.money(net),
          shiftOrders: (d && d.orders) || {},
          shiftEmpty: chans.length === 0,
        });
      })
      .catch(function () { self.setData({ shiftEmpty: true }); });
  },

  /** 复制交接文本：摊主/帮工留档或微信互发 */
  copyShiftText: function () {
    var d = this.data;
    if (!d.shiftChannels || !d.shiftChannels.length) {
      wx.showToast({ title: '今日还没有收款', icon: 'none' }); return;
    }
    // 金额统一 fmt.money（千分位 + 两位小数）：这是要粘给帮工对现金箱的
    // 钱数凭据，12.3 → ¥12.30、1234.5 → ¥1,234.50，与全工程金额口径一致
    var lines = ['【千摊智脑 · 交接班对账】' + d.shiftDate];
    d.shiftChannels.forEach(function (c) {
      lines.push(c.label + '：¥' + fmt.money(c.amount) + '（' + c.count + ' 笔）'
        + (c.refunded > 0 ? '，退款 ¥' + fmt.money(c.refunded) : ''));
    });
    lines.push('收款合计 ¥' + fmt.money(d.shiftReceived) + (d.shiftRefund > 0 ? '，退款 ¥' + fmt.money(d.shiftRefund) : ''));
    lines.push('实收净额 ¥' + fmt.money(d.shiftNet));
    var o = d.shiftOrders || {};
    lines.push('挂单 ' + (o.held || 0) + ' 笔 · 赊账 ' + (o.credit || 0) + ' 笔 · 退款 ' + (o.refunded || 0) + ' 笔');
    wx.setClipboardData({
      data: lines.join('\n'),
      success: function () { wx.showToast({ title: '已复制，可粘贴发给帮工', icon: 'none' }); },
    });
  },

  /** 加载员工列表 + 角色定义 */
  onPullDownRefresh: function () {
    this.loadShiftSummary();
    this.loadInactive();
    this.loadAll().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  loadAll: function () {
    var self = this;
    this.setData({ loading: true, loadError: false });
    return Promise.all([
      app.request({ url: '/staff' }).catch(function () { return null; }),
      app.request({ url: '/staff/roles' }).catch(function () { return null; })
    ]).then(function (results) {
      var staffData = results[0];
      var rolesData = results[1];
      if (!Array.isArray(staffData)) {
        self.setData({ loading: false, loadError: true });
        return;
      }
      // app.request 已解包 {code:0, data:...} → data
      var roles = Array.isArray(rolesData) ? rolesData : [];
      // 由后端角色清单派生 picker 选项：过滤掉 market_admin（与单摊贩业务无关）
      // 后端未返回 owner 时也排除 owner（摊主本人不该出现在"添加员工"下拉里）
      var formRoleSet = {};
      FORM_ROLES.forEach(function (r) { formRoleSet[r] = true; });
      var roleOptions = roles
        .filter(function (r) { return formRoleSet[r.role]; })
        .map(function (r) { return { role: r.role, label: ROLE_LABELS[r.role] || r.role }; });
      // 后端未返回任何可选项时回退到 FORM_ROLES 默认集，避免 picker 为空
      if (roleOptions.length === 0) {
        roleOptions = FORM_ROLES.map(function (r) { return { role: r, label: ROLE_LABELS[r] || r }; });
      }
      // WXML 不再写 (name||'工').slice(0,1)：3.18.0 编译器对 {{}} 内方法调用
      // 报 unexpected token `.`，姓氏首字在此预计算（initial）。
      var withInitial = (Array.isArray(staffData) ? staffData : []).map(function (s) {
        var copy = {};
        for (var k in s) copy[k] = s[k];
        copy.initial = (s.name || '工').slice(0, 1);
        return copy;
      });
      self.setData({
        staffList: withInitial,
        roles: roles,
        roleOptions: roleOptions,
        roleOptionsReady: true,
        loading: false
      });
    });
  },

  /** 加载已停用员工（懒加载，切换显示时触发；概览卡的已停用计数同步刷新） */
  loadInactive: function () {
    var self = this;
    this.setData({ loadingInactive: true });
    app.request({ url: '/staff?include_inactive=true' })
      .then(function (data) {
        var all = Array.isArray(data) ? data : [];
        var inactive = all.filter(function (s) { return s.is_active === false; }).map(function (s) {
          var copy = {};
          for (var k in s) copy[k] = s[k];
          copy.initial = (s.name || '工').slice(0, 1);
          return copy;
        });
        self.setData({
          inactiveList: inactive,
          inactiveCount: inactive.length,
          loadingInactive: false
        });
      })
      .catch(function () { self.setData({ loadingInactive: false }); });
  },

  /** 切换"已停用员工"列表显示 */
  toggleInactive: function () {
    var next = !this.data.showInactive;
    this.setData({ showInactive: next });
    if (next) this.loadInactive();
  },

  /** 恢复已停用员工 */
  reactivate: function (e) {
    var self = this;
    var sid = e.currentTarget.dataset.id;
    var staff = this.data.inactiveList.find(function (s) { return s.staff_id === sid; });
    var name = staff ? staff.name : '该员工';
    // N5：恢复是写操作，确认回调连点会重复 PUT（同 trace._batchBusy 实例锁）
    if (this._staffBusy) return;
    ui.confirm({
      title: '确认恢复',
      content: '恢复后 ' + name + ' 可重新进行操作。确定吗？',
    }).then(function (ok) {
      if (!ok || self._staffBusy) return;
      self._staffBusy = true;
      app.request({ url: '/staff/' + sid, method: 'PUT', data: { is_active: true } })
        .then(function () {
          self._staffBusy = false;
          wx.showToast({ title: '已恢复 ' + name, icon: 'success' });
          self.loadInactive();
          self.loadAll();
        })
        .catch(function (err) { self._staffBusy = false; self._writeFail(err, '恢复'); });
    });
  },

  /** 打开表单 */
  openForm: function (e) {
    // stopMaskTap 防止穿透关闭
    this.setData({ expandedId: '' });
    if (this.data.formSubmitting) return;
    var mode = e ? e.currentTarget.dataset.mode : 'create';
    if (mode === 'edit') {
      var sid = e.currentTarget.dataset.id;
      var staff = this.data.staffList.find(function (s) { return s.staff_id === sid; });
      if (!staff) return;
      this.setData({
        formVisible: true, formMode: 'edit', formStaffId: sid,
        form: { name: staff.name, phone: staff.phone || '', role: staff.role, pin_code: '' },
        formPinCleared: false
      });
    } else {
      this.setData({
        formVisible: true, formMode: 'create', formStaffId: '',
        form: { name: '', phone: '', role: 'cashier', pin_code: '' },
        formPinCleared: false
      });
    }
  },

  closeForm: function () {
    if (this.data.formSubmitting) return;
    this.setData({ formVisible: false });
  },

  onFormField: function (e) {
    var field = e.currentTarget.dataset.field;
    var val = e.detail.value !== undefined ? e.detail.value : e.currentTarget.dataset.val;
    var up = {};
    up['form.' + field] = val;
    // 编辑模式下用户改了 PIN 输入框，重置 formPinCleared 标记
    if (field === 'pin_code' && this.data.formMode === 'edit') {
      up.formPinCleared = false;
    }
    this.setData(up);
  },

  /** 角色单选：picker 迁移到 ui.pickFrom（选项来自 /staff/roles 动态清单） */
  onRolePick: function () {
    var self = this;
    var opts = this.data.roleOptions || [];
    var options = opts.map(function (o) {
      return { label: o.label || o.role, value: o.role };
    });
    if (!options.length) { ui.toast('角色清单加载中，请稍后'); return Promise.resolve(null); }
    return ui.pickFrom({
      title: '选择员工角色',
      options: options,
      value: this.data.form.role,
      searchable: false,
    }).then(function (r) {
      if (!r) return null;
      self.setData({ 'form.role': r.value });
      return null;
    });
  },

  /** 编辑模式下显式清空已有 PIN：标记 formPinCleared=true 并清空输入框 */
  clearPin: function () {
    if (this.data.formMode !== 'edit') return;
    this.setData({ 'form.pin_code': '', formPinCleared: true });
  },

  /** 提交表单 */
  submitForm: function () {
    var self = this;
    if (this.data.formSubmitting) return;
    var form = this.data.form;
    if (!form.name || !form.name.trim()) {
      wx.showToast({ title: '请输入员工姓名', icon: 'none' });
      return;
    }
    // 与后端 _PIN_PATTERN 同口径前置校验，避免 422 往返
    if (form.pin_code && !/^\d{4,6}$/.test(String(form.pin_code).trim())) {
      wx.showToast({ title: 'PIN 需为 4-6 位数字', icon: 'none' });
      return;
    }
    // 修复（MOD-49）：后端 QA-21 已将创建员工 PIN 改为必填（缺失→422），前端同步拦截
    if (this.data.formMode === 'create' && !(form.pin_code && String(form.pin_code).trim())) {
      wx.showToast({ title: '请设置员工 PIN（4-6 位数字）', icon: 'none' });
      return;
    }
    this.setData({ formSubmitting: true });

    var url = this.data.formMode === 'create' ? '/staff' : '/staff/' + this.data.formStaffId;
    var method = this.data.formMode === 'create' ? 'POST' : 'PUT';
    var phoneTrim = (form.phone || '').trim();
    var body = { name: form.name.trim(), phone: phoneTrim || undefined, role: form.role };
    // 编辑模式下：
    //  - 用户输入了新 PIN：传新值；
    //  - 用户点了"清空 PIN"按钮：传 pin_code='' 显式清空（区别于"不改"）；
    //  - 用户没动 PIN：不传字段。
    // 创建模式下：空 PIN 不传字段。
    if (form.pin_code) {
      body.pin_code = form.pin_code;
    } else if (this.data.formMode === 'edit' && this.data.formPinCleared) {
      body.pin_code = '';
    }
    if (!body.phone) delete body.phone;

    app.request({ url: url, method: method, data: body })
      .then(function () {
        wx.showToast({ title: self.data.formMode === 'create' ? '已添加' : '已更新', icon: 'success' });
        self.setData({ formVisible: false, formSubmitting: false });
        self.loadAll();
      })
      .catch(function (err) {
        // N5：失败保留表单与已填内容，仅恢复按钮状态；网络/401/403 由 _writeFail 补可操作引导
        self.setData({ formSubmitting: false });
        self._writeFail(err, self.data.formMode === 'create' ? '添加' : '更新');
      });
  },

  /** 停用员工 */
  deactivate: function (e) {
    var self = this;
    var sid = e.currentTarget.dataset.id;
    var staff = this.data.staffList.find(function (s) { return s.staff_id === sid; });
    var name = staff ? staff.name : '该员工';
    // N5：停用是破坏性写操作，确认回调连点会重复 DELETE
    if (this._staffBusy) return;
    ui.danger({
      title: '确认停用',
      content: '停用后 ' + name + ' 将无法进行任何操作。可在"已停用"列表恢复。确定吗？',
      consequence: '停用后 ' + name + ' 将无法登录并进行任何操作，需到「已停用」列表手动恢复。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok || self._staffBusy) return;
      self._staffBusy = true;
      app.request({ url: '/staff/' + sid, method: 'DELETE' })
        .then(function () {
          self._staffBusy = false;
          wx.showToast({ title: '已停用 ' + name, icon: 'success' });
          self.loadAll();
          if (self.data.showInactive) self.loadInactive();
        })
        .catch(function (err) { self._staffBusy = false; self._writeFail(err, '停用'); });
    });
  },

  /** 展开/折叠权限列表 */
  toggleExpand: function (e) {
    var sid = e.currentTarget.dataset.id;
    this.setData({ expandedId: this.data.expandedId === sid ? '' : sid });
  }
});
