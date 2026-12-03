/**
 * 摊位设置 — 从「我的」页面拆出的独立设置页
 * 基础信息 + 建议偏好 + 皮肤主题
 */
var app = getApp();
var ui = require('../../utils/ui');
var haptic = require('../../utils/haptic');
var Theme = require('../../utils/theme');
var skinBehavior = require('../../utils/skin-behavior');

// ── R2 G4 · 摊位分区（配置存后端 Merchant.preferences JSON）──────────
// 本机缓存键：库存 / 盘点页据此做纯本地分区筛选，不新增网络请求。
var ZONE_CONFIG_KEY = 'qt_zone_config';

/** 生成本机新建分区 id（后端只校验字符集与唯一性）。 */
function makeZoneId() {
  return 'zone-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6);
}

/** 规范化分区配置：缺省 / 脏数据一律降级为空值，避免筛选误判。 */
function normalizeZoneConfig(raw) {
  var zones = [];
  var assignments = {};
  if (raw && typeof raw === 'object') {
    if (Array.isArray(raw.zones)) {
      zones = raw.zones.filter(function (z) {
        return z && typeof z.id === 'string' && z.id && typeof z.name === 'string' && z.name;
      }).map(function (z) { return { id: z.id, name: z.name }; });
    }
    if (raw.zone_assignments && typeof raw.zone_assignments === 'object'
        && !Array.isArray(raw.zone_assignments)) {
      assignments = raw.zone_assignments;
    }
  }
  return { zones: zones, zone_assignments: assignments };
}

// 旧存储值 → 权威方言键（与 voice.js _dialectAliases、后端 DIALECT_MAP 兼容键对齐）
var DIALECT_ALIASES = { sichuanese: 'sichuan', shanghainese: 'mandarin', southwest: 'mandarin' };
function normalizeDialect(code) {
  if (!code) return 'mandarin';
  return DIALECT_ALIASES[code] || code;
}

// ── N9 G1 · 供应商证照台账（与 pages/supplier 同字段口径）──────────
// 复用 GET/PUT /catalog/suppliers/{id} 的 certificates；到期汇总读纯读端点
// /insights/expiring-certificates。字段：[{type, no, issued_at, expires_at, note}]
var CERT_TYPE_OPTIONS = [
  { value: 'business_license', label: '营业执照' },
  { value: 'production_license', label: '生产许可证' },
  { value: 'pesticide_report', label: '农残检测报告' },
  { value: 'animal_quarantine', label: '动物防疫/检疫证' },
  { value: 'health_cert', label: '健康证' },
  { value: 'other', label: '其它' },
];
var CERT_TYPE_VALUES = CERT_TYPE_OPTIONS.map(function (o) { return o.value; });
var CERT_TYPE_LABELS = CERT_TYPE_OPTIONS.reduce(function (m, o) { m[o.value] = o.label; return m; }, {});

function parseDateStr(s) {
  if (!s) return null;
  var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(s).slice(0, 10));
  if (!m) return null;
  var y = Number(m[1]), mo = Number(m[2]), d = Number(m[3]);
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return null;
  var t = Date.UTC(y, mo - 1, d);
  var dt = new Date(t);
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 || dt.getUTCDate() !== d) return null;
  return t;
}

/** 30 / 7 / 0 天分档：≤30 天 banner-warn；≤7 天 / 已过期 banner-danger。 */
function certLevelOf(expiresAt) {
  var exp = parseDateStr(expiresAt);
  if (exp === null) return { level: 'none', banner: '', text: '未登记到期日' };
  var now = new Date();
  var today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  var daysLeft = Math.round((exp - today) / 86400000);
  if (daysLeft < 0) return { level: 'expired', banner: 'banner-danger', text: '已过期 ' + (-daysLeft) + ' 天' };
  if (daysLeft <= 7) return { level: 'danger', banner: 'banner-danger', text: daysLeft + ' 天内到期（≤7 天）' };
  if (daysLeft <= 30) return { level: 'warn', banner: 'banner-warn', text: daysLeft + ' 天内到期（≤30 天）' };
  return { level: 'ok', banner: '', text: '剩余 ' + daysLeft + ' 天' };
}

function decorateCert(c, index) {
  var lv = certLevelOf(c.expires_at);
  return {
    _key: 'cert-' + index,
    type: c.type, no: c.no || '', issued_at: c.issued_at || '',
    expires_at: c.expires_at || '', note: c.note || '',
    _typeLabel: CERT_TYPE_LABELS[c.type] || '其它',
    _level: lv.level, _banner: lv.banner, _levelText: lv.text,
  };
}

function redecorate(list) {
  return list.map(function (c, i) { return decorateCert(c, i); });
}

function normalizeCertList(raw) {
  var list = raw;
  if (typeof list === 'string') {
    try { list = JSON.parse(list); } catch (e) { return []; }
  }
  if (!Array.isArray(list)) return [];
  return redecorate(list.filter(function (c) {
    return c && typeof c === 'object' && CERT_TYPE_VALUES.indexOf(c.type) >= 0;
  }));
}

function cleanCertForSave(c) {
  return {
    type: c.type,
    no: String(c.no || '').trim(),
    issued_at: c.issued_at || null,
    expires_at: c.expires_at || null,
    note: String(c.note || '').trim() || null,
  };
}

function certSummaryOf(list) {
  var total = 0, expired = 0;
  list.forEach(function (c) {
    if (c._level === 'expired') { total += 1; expired += 1; }
    else if (c._level === 'danger' || c._level === 'warn') total += 1;
  });
  return { total: total, expired: expired, hasDanger: expired > 0 };
}

// N7 F-04：名称云同步失败原因。app.request 对 network_error / 401 不弹全局 toast，
// 空 catch 会让失败彻底静默；这里按错误类型给出可操作原因，供持久提示位使用。
function nameErrDetail(err) {
  if (!err) return '未知原因';
  if (err.type === 'network_error') return '网络异常，未连接后端';
  if (err.type === 'auth_expired' || err.type === 'need_login' || err.type === 'staff_auth_expired') return '登录状态已过期';
  if (err.statusCode === 403) return '当前身份无此权限';
  return (err.body && (err.body.detail || err.body.message)) || '云端未确认';
}

Page({
  behaviors: [skinBehavior],
  data: {
    skinClass: '',
    // 基础信息
    merchantName: '',
    nameSyncError: '', // N7 F-04：摊位名称云同步失败持久提示位（含重试入口）
    cityOptions: ['上海', '北京', '广州', '深圳', '杭州', '南京', '成都', '武汉', '重庆', '西安'],
    cityIndex: 0,
    merchantCity: '上海',
    // 方言选项与 voice.js _dialectOptions / 后端 DIALECT_MAP 权威键统一（M4）
    dialects: ['普通话', '四川话', '粤语', '河南话', '山东话'],
    dialectValues: ['mandarin', 'sichuan', 'cantonese', 'henan', 'shandong'],
    dialectIndex: 0,
    voiceDialect: 'mandarin',
    hoursOptions: ['早市 (6:00-12:00)', '午市 (12:00-18:00)', '晚市 (18:00-24:00)', '全天'],
    hoursValues: ['morning', 'noon', 'evening', 'all'],
    hoursIndex: 0,
    businessHours: 'morning',
    notificationEnabled: true,
    // 每日营收目标（首页 hero 显示进度；0/空 = 不设）
    dailyTarget: '',
    // 建议偏好
    riskProfile: 'neutral',
    // 皮肤主题
    skinManual: null, // morning/evening/auto
    // 顾客扫码点单码（GET /pos/customer-stall-code，首次访问自动签发）
    stallCode: '',
    showStallQRModal: false,
    stallQrImageUrl: '',
    stallQrLoading: false,
    stallQrError: '', stallQrMatrix: [],
    // N9 G1：证照台账（供应商选择 + 增删改 + 30/7/0 天分档 + 到期汇总）
    certSupplierNames: [], certSupplierIds: [], certSupplierIndex: 0, certSupplierId: '',
    certList: [], certLoading: false, certError: '', certSaving: false, certDirty: false,
    showCertForm: false, certEditIndex: -1, certTypeIndex: 0,
    certForm: { type: 'business_license', no: '', issued_at: '', expires_at: '', note: '' },
    certFormError: '',
    certTypeLabels: CERT_TYPE_OPTIONS.map(function (o) { return o.label; }),
    certSummary: { total: 0, expired: 0, hasDanger: false },
    certExpiringTotal: 0, certExpiringExpired: 0,
    // R2 G4：摊位分区（分区增删改 + SKU 指派）
    zoneList: [], zoneSkuList: [], zoneAssignments: {},
    zonePickerNames: ['未分区'], zonePickerValues: [''],
    zoneLoading: false, zoneError: '', zoneSaving: false, zoneDirty: false,
    zoneFormShow: false, zoneFormName: '', zoneFormError: '', zoneEditIndex: -1,
  },

  stopMaskTap: function () {},

  onShow: function () {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限修改摊位设置', icon: 'none' });
      // A1-06：句柄挂实例 + 卸载/隐藏清理 + 回退前 getCurrentPages 栈顶 route 校验，
      // 避免用户提前离开后被多退一级。
      var self = this;
      var pages = getCurrentPages();
      var selfRoute = pages.length ? pages[pages.length - 1].route : '';
      if (this._backTimer) clearTimeout(this._backTimer);
      this._backTimer = setTimeout(function () {
        self._backTimer = null;
        var cur = getCurrentPages();
        var top = cur.length ? cur[cur.length - 1] : null;
        if (!top || top.route !== selfRoute) return;
        wx.navigateBack({ fail: function () { wx.switchTab({ url: '/pages/index/index' }); } });
      }, 700);
      return;
    }
    this.applySkin();
    // 同步本地手动皮肤选择（用于"皮肤主题"单选回显）
    this.setData({ skinManual: app.globalData.skinManual || 'auto' });
    this.loadSettings();
    this.loadZoneConfig();
    this.loadStallCode();
    this.loadCertExpiring();
    this.loadCertSuppliers();
  },

  // A1-06：清理无权限延时回退句柄
  onHide: function () { this._clearBackTimer(); },
  onUnload: function () {
    this._clearBackTimer();
    this._rotateBusy = false;
    require('../../utils/page-cleanup').cleanup(this);
  },
  _clearBackTimer: function () {
    if (this._backTimer) { clearTimeout(this._backTimer); this._backTimer = null; }
  },

  // ==================== 顾客扫码点单码 ====================

  loadStallCode: function () {
    var self = this;
    app.request({ url: '/pos/customer-stall-code', silentError: true }).then(function (data) {
      if (data && data.code) self.setData({ stallCode: data.code });
    }).catch(function () { /* 点单码是辅助信息，静默降级 */ });
  },

  showStallQR: function () {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限查看点单码', icon: 'none' });
      return;
    }
    // QR 端点要求摊主鉴权，<image> 组件带不了 Authorization 头——先 downloadFile
    // 到临时文件再展示（保存到相册复用同一临时文件，不二次下载）。
    // 后端未配置 CUSTOMER_QR_BASE_URL 时 QR 端点 503（fail-closed，同追溯码口径）。
    var self = this;
    this.setData({ showStallQRModal: true, stallQrError: '', stallQrMatrix: [], stallQrImageUrl: '', stallQrLoading: true });
    if (!self.data.stallCode) this.loadStallCode();
    var token = app.globalData.staffToken || app.globalData.accessToken;
    wx.downloadFile({
      url: app.globalData.apiBase + '/pos/customer-stall-code/qrcode',
      header: token ? { Authorization: 'Bearer ' + token } : {},
      success: function (res) {
        // fail-closed：非 200 的响应体不是 PNG——此前不校验 statusCode，后端未配
        // CUSTOMER_QR_BASE_URL 返回 503 时错误体被塞进 <image> 变破图。
        if (!res || res.statusCode !== 200 || !res.tempFilePath) {
          self._stallQrFail(res && res.statusCode);
          return;
        }
        self.setData({ stallQrImageUrl: res.tempFilePath, stallQrLoading: false });
      },
      fail: function () {
        // 与后端 fail-closed 原则对齐：绝不兜底本地生成占位域名 / DEMO 码的
        // 二维码（库中不存在的码扫出来即「点单码已失效」，印出去就是无效页）
        self._stallQrFail(0);
      }
    });
  },

  /** 点单码下载失败的统一错误态：如实说明原因与下一步，不伪造可打印的码 */
  _stallQrFail: function (statusCode) {
    var msg;
    if (statusCode === 503) {
      msg = '点单二维码未生成：需在后端配置 CUSTOMER_QR_BASE_URL（备案 H5 规则前缀）后重新打开本页';
    } else if (statusCode === 401 || statusCode === 403) {
      msg = '无权限获取点单二维码，请用摊主身份登录后重试';
    } else if (!statusCode) {
      msg = '二维码下载失败，请检查网络后重试';
    } else {
      msg = '二维码下载失败（状态码 ' + statusCode + '），请重试';
    }
    this.setData({
      stallQrLoading: false,
      stallQrImageUrl: '',
      stallQrMatrix: [],
      stallQrError: msg
    });
  },

  closeStallQR: function () {
    this.setData({ showStallQRModal: false, stallQrError: '' });
  },

  saveStallQR: function () {
    var self = this;
    if (!self.data.stallQrImageUrl) {
      // 无真实二维码（下载失败/未配置）时不假装可保存：改复制真实码值，
      // 绝不诱导摊主打印本地兜底生成的无效二维码
      if (self.data.stallCode) {
        wx.setClipboardData({
          data: self.data.stallCode,
          success: function () { wx.showToast({ title: '码值已复制，配置 CUSTOMER_QR_BASE_URL 后可重新生成二维码', icon: 'none', duration: 2600 }); }
        });
      } else {
        wx.showToast({ title: '二维码尚未就绪，请稍后重试', icon: 'none' });
      }
      return;
    }
    wx.saveImageToPhotosAlbum({
      filePath: self.data.stallQrImageUrl,
      success: function () {
        wx.showToast({ title: '已保存到相册，可打印张贴', icon: 'success' });
      },
      fail: function () {
        ui.confirm({
          title: '需要授权', content: '请允许保存图片到相册，用于打印顾客点单二维码。',
        }).then(function (ok) { if (ok) wx.openSetting(); });
      }
    });
  },

  rotateStallCode: function () {
    haptic.medium();
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限轮换点单码', icon: 'none' });
      return;
    }
    var self = this;
    // N5：轮换会让旧码立即失效，确认回调连点会重复 POST 再轮换一次
    if (this._rotateBusy) return;
    ui.danger({
      title: '轮换点单码',
      content: '旧二维码将立即失效（贴过的旧海报扫码会提示无效），并生成新码。确定轮换？',
      consequence: '旧二维码将永久失效，已张贴的旧海报扫码会提示无效，需重新打印张贴新码。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok || self._rotateBusy) return;
      self._rotateBusy = true;
      app.request({ url: '/pos/customer-stall-code/reset', method: 'POST', data: {} })
        .then(function (data) {
          self._rotateBusy = false;
          self.setData({ stallCode: data.code, showStallQRModal: false, stallQrError: '' });
          wx.showToast({ title: '点单码已轮换', icon: 'success' });
        })
        .catch(function (err) {
          self._rotateBusy = false;
          // N5：区分网络错误/无权限/业务失败，给摊主明确下一步；业务原因请求层已弹，不重复
          var t = err && err.type;
          if (t === 'auth_expired' || t === 'staff_auth_expired' || t === 'need_login') return;
          var detail = err && err.body && (err.body.detail || err.body.message);
          if (t === 'business_error' || t === 'server_error' || t === 'not_found' || detail) return;
          wx.showToast({
            title: t === 'network_error' ? '网络异常，点单码未轮换，请检查网络后重试'
              : (err && err.statusCode === 403 ? '当前身份无此权限' : '轮换失败，请重试'),
            icon: 'none'
          });
        });
    });
  },

  // ==================== N9 G1 · 证照台账 ====================

  /** 纯读到期汇总；失败静默降级，不阻塞设置页。 */
  loadCertExpiring: function () {
    var self = this;
    app.request({ url: '/insights/expiring-certificates', data: { days: 30 }, silentError: true })
      .then(function (d) {
        var data = d || {};
        var items = Array.isArray(data.items) ? data.items : [];
        var total = Number(data.total);
        if (!isFinite(total)) total = items.length;
        var expired = items.filter(function (it) { return it && it.level === 'expired'; }).length;
        self.setData({ certExpiringTotal: total, certExpiringExpired: expired });
      })
      .catch(function () { /* 端点未就绪 / 无权限 / 网络异常：静默保留上次结果 */ });
  },

  /** 供应商下拉选项（证照属供应商主数据，设置页通过选供应商定位台账）。 */
  loadCertSuppliers: function () {
    var self = this;
    app.request({ url: '/catalog/suppliers', data: { limit: 100 }, silentError: true })
      .then(function (d) {
        var items = (d && d.items) || [];
        var names = items.map(function (s) { return s.name || '未命名供应商'; });
        var ids = items.map(function (s) { return String(s.supplier_id); });
        self.setData({ certSupplierNames: names, certSupplierIds: ids, certSupplierIndex: 0 });
        if (ids.length) {
          self.setData({ certSupplierId: ids[0] });
          self.loadCertificates();
        } else {
          self.setData({ certError: '暂无供应商，请先在「供应商管理」创建后再登记证照' });
        }
      })
      .catch(function () {
        self.setData({ certError: '供应商列表加载失败，请检查网络后点「重试证照」' });
      });
  },

  retryCertificates: function () {
    this.setData({ certError: '' });
    if (!this.data.certSupplierId) this.loadCertSuppliers();
    else this.loadCertificates();
  },

  onCertSupplierChange: function () {
    var self = this;
    var names = this.data.certSupplierNames || [];
    var ids = this.data.certSupplierIds || [];
    if (!names.length) { ui.toast('暂无供应商'); return Promise.resolve(null); }
    var options = names.map(function (n, i) {
      return { label: n, value: ids[i] || ('idx-' + i) };
    });
    return ui.pickFrom({
      title: '选择供应商',
      options: options,
      value: this.data.certSupplierId,
      searchable: names.length > 6,
    }).then(function (r) {
      if (!r) return null;
      var idx = 0;
      for (var i = 0; i < ids.length; i++) { if (ids[i] === r.value) { idx = i; break; } }
      var id = ids[idx] || '';
      self.setData({ certSupplierIndex: idx, certSupplierId: id, certError: '' });
      if (id) self.loadCertificates();
      else self.setData({ certList: [], certSummary: { total: 0, expired: 0, hasDanger: false } });
      return null;
    });
  },

  loadCertificates: function () {
    var self = this;
    var id = this.data.certSupplierId;
    if (!id) return;
    this.setData({ certLoading: true, certError: '' });
    app.request({ url: '/catalog/suppliers/' + id }).then(function (d) {
      var list = normalizeCertList(d && d.certificates);
      self.setData({
        certList: list, certSummary: certSummaryOf(list),
        certLoading: false, certDirty: false, certError: '',
      });
    }).catch(function (err) {
      var detail = err && err.body && (err.body.detail || err.body.message);
      self.setData({
        certLoading: false,
        certError: detail ? String(detail) : '网络异常，请检查网络后重试',
      });
    });
  },

  openAddCert: function () {
    this.setData({
      showCertForm: true, certEditIndex: -1, certTypeIndex: 0, certFormError: '',
      certForm: { type: 'business_license', no: '', issued_at: '', expires_at: '', note: '' },
    });
  },

  openEditCert: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var c = this.data.certList[idx];
    if (!c) return;
    var ti = CERT_TYPE_VALUES.indexOf(c.type);
    this.setData({
      showCertForm: true, certEditIndex: idx, certTypeIndex: ti >= 0 ? ti : 0, certFormError: '',
      certForm: {
        type: c.type, no: c.no || '', issued_at: c.issued_at || '',
        expires_at: c.expires_at || '', note: c.note || '',
      },
    });
  },

  closeCertForm: function () { this.setData({ showCertForm: false, certFormError: '' }); },

  onCertFormField: function (e) {
    var f = e.currentTarget.dataset.field;
    if (!f) return;
    var patch = { certFormError: '' };
    patch['certForm.' + f] = e.detail.value;
    this.setData(patch);
  },

  onCertTypeChange: function () {
    var self = this;
    var labels = this.data.certTypeLabels || [];
    var options = labels.map(function (l, i) {
      return { label: l, value: CERT_TYPE_VALUES[i] || 'other' };
    });
    return ui.pickFrom({
      title: '证照类型',
      options: options,
      value: CERT_TYPE_VALUES[this.data.certTypeIndex] || 'other',
      searchable: false,
    }).then(function (r) {
      if (!r) return null;
      var idx = CERT_TYPE_VALUES.indexOf(r.value);
      if (idx < 0) idx = 0;
      self.setData({
        certTypeIndex: idx,
        'certForm.type': CERT_TYPE_VALUES[idx] || 'other',
        certFormError: '',
      });
      return null;
    });
  },

  onCertIssuedChange: function () {
    var self = this;
    return ui.pickDate({
      title: '选择签发日',
      value: this.data.certForm.issued_at || '',
      quick: false,
    }).then(function (v) {
      if (!v) return null;
      self.setData({ 'certForm.issued_at': v, certFormError: '' });
      return null;
    });
  },

  onCertExpiresChange: function () {
    var self = this;
    return ui.pickDate({
      title: '选择到期日',
      value: this.data.certForm.expires_at || '',
      quick: false,
    }).then(function (v) {
      if (!v) return null;
      self.setData({ 'certForm.expires_at': v, certFormError: '' });
      return null;
    });
  },

  saveCertForm: function () {
    haptic.success();
    if (!this.data.certSupplierId) { this.setData({ certFormError: '请先选择供应商' }); return; }
    var f = this.data.certForm;
    if (!f.no || !String(f.no).trim()) { this.setData({ certFormError: '请填写证照号' }); return; }
    if (f.issued_at && parseDateStr(f.issued_at) === null) { this.setData({ certFormError: '签发日格式不正确（YYYY-MM-DD）' }); return; }
    if (f.expires_at && parseDateStr(f.expires_at) === null) { this.setData({ certFormError: '到期日格式不正确（YYYY-MM-DD）' }); return; }
    var raw = {
      type: CERT_TYPE_VALUES[this.data.certTypeIndex] || 'other',
      no: String(f.no).trim(),
      issued_at: f.issued_at || '', expires_at: f.expires_at || '',
      note: String(f.note || '').trim(),
    };
    var list = this.data.certList.slice();
    if (this.data.certEditIndex >= 0) list.splice(this.data.certEditIndex, 1, raw);
    else list.push(raw);
    var decorated = redecorate(list);
    this.setData({
      certList: decorated, certSummary: certSummaryOf(decorated),
      certDirty: true, showCertForm: false, certFormError: '',
    });
  },

  removeCert: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var self = this;
    ui.danger({
      title: '删除证照', content: '确定删除这张证照？点「保存证照台账」后生效。',
      consequence: '该证照会从台账移除，保存后生效，需重新录入才能恢复。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      var list = self.data.certList.slice();
      list.splice(idx, 1);
      var decorated = redecorate(list);
      self.setData({ certList: decorated, certSummary: certSummaryOf(decorated), certDirty: true });
    });
  },

  saveCertificates: function () {
    var self = this;
    var id = this.data.certSupplierId;
    if (!id || this.data.certSaving) return;
    var payload = this.data.certList.map(cleanCertForSave);
    this.setData({ certSaving: true, certError: '' });
    app.request({ url: '/catalog/suppliers/' + id, method: 'PUT', data: { certificates: payload } })
      .then(function () {
        self.setData({ certSaving: false, certDirty: false });
        self.loadCertExpiring();
        wx.showToast({ title: '证照台账已保存', icon: 'success' });
      })
      .catch(function (err) {
        var detail = err && err.body && (err.body.detail || err.body.message);
        self.setData({
          certSaving: false,
          certError: '保存失败：' + (detail ? String(detail) : '网络异常，请检查网络') + '。本地修改仍保留，请重试保存。',
        });
        wx.showToast({ title: '证照保存失败，见页内提示', icon: 'none' });
      });
  },

  goSupplierCerts: function () {
    wx.navigateTo({ url: '/pages/supplier/supplier' });
  },

  // ==================== R2 G4 · 摊位分区 ====================

  /** 拉取可指派商品列表（/inventory/current，与库存 / 盘点页同源 product_id）。 */
  loadZoneConfig: function () {
    var self = this;
    if (!this._zonePrefs) {
      var cached = {};
      try { cached = wx.getStorageSync(ZONE_CONFIG_KEY) || {}; } catch (e) { cached = {}; }
      var cfg = normalizeZoneConfig(cached);
      this._zonePrefs = { zones: cfg.zones, zone_assignments: cfg.zone_assignments };
    }
    this._zoneSkus = [];
    this.setData({ zoneLoading: true, zoneError: '' });
    app.request({ url: '/inventory/current', silentError: true })
      .then(function (items) {
        self._zoneSkus = Array.isArray(items) ? items : [];
        self.setData({ zoneLoading: false });
        self._rebuildZoneView();
      })
      .catch(function () {
        self._zoneSkus = [];
        self.setData({
          zoneLoading: false,
          zoneError: '商品列表加载失败，可先管理分区或点「重试分区」',
        });
        self._rebuildZoneView();
      });
  },

  /** 写本机缓存；权威源仍是后端 preferences JSON。 */
  _cacheZoneConfig: function (zones, assignments) {
    var cfg = normalizeZoneConfig({ zones: zones, zone_assignments: assignments });
    try { wx.setStorageSync(ZONE_CONFIG_KEY, cfg); } catch (e) {}
  },

  /** 由「当前草稿」重建分区列表 + SKU 指派视图（幂等，多来源到达均可调用）。 */
  _rebuildZoneView: function () {
    var prefs = this._zonePrefs || { zones: [], zone_assignments: {} };
    var cfg = normalizeZoneConfig(prefs);
    var zones = cfg.zones;
    var assignments = cfg.zone_assignments;
    var skus = this._zoneSkus || [];
    var names = ['未分区'];
    var values = [''];
    zones.forEach(function (z) { names.push(z.name); values.push(z.id); });
    var skuList = skus.map(function (s) {
      var pid = String(s.product_id);
      var zid = assignments[pid] || '';
      var zi = values.indexOf(zid);
      return {
        product_id: pid,
        product_name: s.product_name || ('商品' + pid),
        zone_id: zid,
        zone_index: zi >= 0 ? zi : 0,
        zone_name: zi >= 0 ? names[zi] : '未分区',
      };
    });
    this.setData({
      zoneList: zones,
      zoneAssignments: assignments,
      zoneSkuList: skuList,
      zonePickerNames: names,
      zonePickerValues: values,
    });
  },

  /** 提交本地草稿（改名 / 增删分区 / 改指派），标记未保存。 */
  _commitZoneDraft: function (zones, assignments) {
    this._zonePrefs = { zones: zones, zone_assignments: assignments };
    this.setData({ zoneDirty: true, zoneError: '' });
    this._rebuildZoneView();
  },

  openAddZone: function () {
    this.setData({ zoneFormShow: true, zoneFormName: '', zoneFormError: '', zoneEditIndex: -1 });
  },

  openEditZone: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var z = this.data.zoneList[idx];
    if (!z) return;
    this.setData({
      zoneFormShow: true, zoneFormName: z.name,
      zoneFormError: '', zoneEditIndex: idx,
    });
  },

  closeZoneForm: function () {
    this.setData({ zoneFormShow: false, zoneFormError: '' });
  },

  onZoneNameInput: function (e) {
    this.setData({ zoneFormName: e.detail.value, zoneFormError: '' });
  },

  saveZoneForm: function () {
    var name = String(this.data.zoneFormName || '').trim();
    if (!name) { this.setData({ zoneFormError: '请填写分区名称' }); return; }
    if (name.length > 20) { this.setData({ zoneFormError: '分区名称不能超过 20 个字' }); return; }
    var list = this.data.zoneList.map(function (z) { return { id: z.id, name: z.name }; });
    var idx = this.data.zoneEditIndex;
    if (idx >= 0 && list[idx]) list[idx] = { id: list[idx].id, name: name };
    else list.push({ id: makeZoneId(), name: name });
    this.setData({ zoneFormShow: false, zoneFormError: '' });
    this._commitZoneDraft(list, this.data.zoneAssignments);
  },

  removeZone: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var z = this.data.zoneList[idx];
    if (!z) return;
    var self = this;
    ui.danger({
      title: '删除分区',
      content: '删除后该分区下的商品变为「未分区」，点「保存分区设置」后生效。',
      consequence: '该分区会被移除，其下商品全部变为「未分区」，保存后生效。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      var list = self.data.zoneList.filter(function (_, i) { return i !== idx; });
      var assignments = Object.assign({}, self.data.zoneAssignments);
      Object.keys(assignments).forEach(function (k) {
        if (assignments[k] === z.id) delete assignments[k];
      });
      self._commitZoneDraft(list, assignments);
    });
  },

  onZoneAssignChange: function (e) {
    var self = this;
    var idx = Number(e.currentTarget.dataset.index);
    var item = this.data.zoneSkuList[idx];
    if (!item) return Promise.resolve(null);
    var names = this.data.zonePickerNames || ['未分区'];
    var values = this.data.zonePickerValues || [''];
    var options = names.map(function (n, i) { return { label: n, value: String(i) }; });
    return ui.pickFrom({
      title: '选择分区 · ' + (item.product_name || ''),
      options: options,
      value: String(item.zone_index == null ? 0 : item.zone_index),
      searchable: names.length > 6,
    }).then(function (r) {
      if (!r) return null;
      var zi = Number(r.value) || 0;
      var zid = values[zi] || '';
      var assignments = Object.assign({}, self.data.zoneAssignments);
      if (zid) assignments[item.product_id] = zid;
      else delete assignments[item.product_id];
      self._commitZoneDraft(self.data.zoneList, assignments);
      return null;
    });
  },

  /** 只提交 zones / zone_assignments 两个可选字段；后端白名单增量更新，
   *  不会覆盖方言 / 城市 / 目标等旧偏好。 */
  saveZones: function () {
    haptic.success();
    var self = this;
    if (this.data.zoneSaving) return;
    var zones = this.data.zoneList.map(function (z) { return { id: z.id, name: z.name }; });
    var ids = {};
    zones.forEach(function (z) { ids[z.id] = true; });
    var clean = {};
    var src = this.data.zoneAssignments || {};
    Object.keys(src).forEach(function (k) {
      if (ids[src[k]]) clean[k] = src[k];
    });
    this.setData({ zoneSaving: true, zoneError: '' });
    app.request({
      url: '/auth/me/preferences', method: 'PUT',
      data: { zones: zones, zone_assignments: clean },
    }).then(function () {
      self._cacheZoneConfig(zones, clean);
      self._zonePrefs = { zones: zones, zone_assignments: clean };
      self.setData({ zoneSaving: false, zoneDirty: false, zoneError: '' });
      self._rebuildZoneView();
      wx.showToast({ title: '分区设置已保存', icon: 'success' });
    }).catch(function (err) {
      var detail = err && err.body && (err.body.detail || err.body.message);
      self.setData({
        zoneSaving: false,
        zoneError: '保存失败：' + (detail ? String(detail) : '网络异常，请检查网络') +
          '。本地修改仍保留，请重试保存。',
      });
      wx.showToast({ title: '分区保存失败，见页内提示', icon: 'none' });
    });
  },

  retryZones: function () {
    this.setData({ zoneError: '' });
    this.loadZoneConfig();
  },

  applySkin: function () {
    // 用 Theme.apply 尊重手动皮肤设置(skinManual),而非强制按小时
    Theme.apply(this);
  },

  loadSettings: function () {
    var storedDialect = normalizeDialect(wx.getStorageSync('voiceDialect'));
    var storedRisk = wx.getStorageSync('riskProfile') || 'neutral';
    var storedHours = wx.getStorageSync('businessHours') || 'morning';
    var storedNotify = wx.getStorageSync('notificationEnabled');
    if (storedNotify === '') storedNotify = true;
    else storedNotify = storedNotify !== false;
    var di = this.data.dialectValues.indexOf(storedDialect);
    var hi = this.data.hoursValues.indexOf(storedHours);
    var cachedTarget = Number(wx.getStorageSync('dailyRevenueTarget_' + (app.getMerchantId() || 'anon'))) || 0;
    this.setData({
      merchantName: app.globalData.merchantName || '',
      voiceDialect: storedDialect, riskProfile: storedRisk,
      businessHours: storedHours, notificationEnabled: storedNotify,
      dialectIndex: di >= 0 ? di : 0, hoursIndex: hi >= 0 ? hi : 0,
      merchantCity: app.getCity(),
      cityIndex: Math.max(0, this.data.cityOptions.indexOf(app.getCity())),
      dailyTarget: cachedTarget > 0 ? String(cachedTarget) : '',
    });
    // 从后端同步偏好设置（跨设备同步）
    var self = this;
    app.request({ url: '/auth/me/preferences', auth: true }).then(function (prefs) {
      if (!prefs) return;
      var dialect = normalizeDialect(prefs.voice_dialect || storedDialect);
      var risk = prefs.risk_profile || storedRisk;
      var hours = prefs.business_hours || storedHours;
      // push_enabled 是推送链路的真实开关；notification_enabled 为历史别名
      var notify = prefs.push_enabled !== undefined
        ? prefs.push_enabled
        : (prefs.notification_enabled !== undefined ? prefs.notification_enabled : storedNotify);
      var city = prefs.merchant_city || app.getCity();
      var target = Number(prefs.daily_revenue_target) || 0;
      var di2 = self.data.dialectValues.indexOf(dialect);
      var hi2 = self.data.hoursValues.indexOf(hours);
      var ci2 = Math.max(0, self.data.cityOptions.indexOf(city));
      self.setData({
        voiceDialect: dialect, riskProfile: risk,
        businessHours: hours, notificationEnabled: notify,
        dialectIndex: di2 >= 0 ? di2 : 0, hoursIndex: hi2 >= 0 ? hi2 : 0,
        merchantCity: city, cityIndex: ci2,
        dailyTarget: target > 0 ? String(target) : '',
      });
      wx.setStorageSync('dailyRevenueTarget_' + (app.getMerchantId() || 'anon'), target);
      // 同步到本地缓存
      wx.setStorageSync('voiceDialect', dialect);
      wx.setStorageSync('riskProfile', risk);
      wx.setStorageSync('businessHours', hours);
      wx.setStorageSync('notificationEnabled', notify);
      app.setCity(city);
      // R2 G4：preferences 里读分区字典，写本机缓存供库存 / 盘点页零请求筛选。
      self._zonePrefs = {
        zones: prefs.zones || [],
        zone_assignments: prefs.zone_assignments || {},
      };
      self._cacheZoneConfig(self._zonePrefs.zones, self._zonePrefs.zone_assignments);
      self._rebuildZoneView();
    }).catch(function () { /* 后端同步失败时使用本地设置，静默处理 */ });
  },

  onNameChange: function (e) { this.setData({ merchantName: e.detail.value }); },
  onDailyTargetInput: function (e) { this.setData({ dailyTarget: e.detail.value }); },
  onRiskChange: function (e) {
    haptic.selection(); this.setData({ riskProfile: e.detail.value }); },
  onDialectChange: function () {
    var self = this;
    var values = this.data.dialectValues || [];
    var options = (this.data.dialects || []).map(function (label, i) {
      return { label: label, value: values[i] || String(i) };
    });
    return ui.pickFrom({
      title: '常用方言',
      options: options,
      value: this.data.voiceDialect,
      searchable: false,
    }).then(function (r) {
      if (!r) return null;
      var index = values.indexOf(r.value);
      if (index < 0) index = 0;
      self.setData({ dialectIndex: index, voiceDialect: values[index] });
      return null;
    });
  },
  onBusinessHoursChange: function () {
    var self = this;
    var values = this.data.hoursValues || [];
    var options = (this.data.hoursOptions || []).map(function (label, i) {
      return { label: label, value: values[i] || String(i) };
    });
    return ui.pickFrom({
      title: '营业时段',
      options: options,
      value: this.data.businessHours,
      searchable: false,
    }).then(function (r) {
      if (!r) return null;
      var index = values.indexOf(r.value);
      if (index < 0) index = 0;
      self.setData({ hoursIndex: index, businessHours: values[index] });
      return null;
    });
  },
  onCityChange: function () {
    var self = this;
    var options = (this.data.cityOptions || []).map(function (c) { return { label: c, value: c }; });
    return ui.pickFrom({
      title: '所在城市',
      options: options,
      value: this.data.merchantCity,
      searchable: true,
    }).then(function (r) {
      if (!r) return null;
      var index = self.data.cityOptions.indexOf(r.value);
      if (index < 0) index = 0;
      self.setData({ cityIndex: index, merchantCity: self.data.cityOptions[index] });
      return null;
    });
  },
  onNotificationToggle: function () {
    // 与「我的」页推送开关同源：后端读 preferences.push_enabled 决定是否下发订阅消息；
    // 实际能否收到还取决于用户在订阅授权弹窗里是否选择「允许」。
    this.setData({ notificationEnabled: !this.data.notificationEnabled });
  },
  /** 皮肤手动切换：morning/noon/evening/auto */
  onSkinChange: function (e) {
    haptic.selection();
    var skin = e.detail.value;
    if (skin === 'auto') {
      app.globalData.skinManual = null;
      wx.removeStorageSync('skinManual');
    } else {
      app.globalData.skinManual = skin;
      wx.setStorageSync('skinManual', skin);
    }
    this.applySkin();
  },

  saveProfile: function () {
    haptic.success();
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限修改摊位设置', icon: 'none' });
      return;
    }
    var targetRaw = String(this.data.dailyTarget || '').trim();
    var target = targetRaw === '' ? 0 : Number(targetRaw);
    if (!isFinite(target) || target < 0 || target > 1e7) {
      wx.showToast({ title: '每日目标需在 0~1000 万之间', icon: 'none' });
      return;
    }
    // 修复（MOD-51）：空摊位名前置拦截（与后端 auth.py「商户名称不能为空」400
    // 同口径），避免本地先生效、云端拒绝导致页头摊位名被清空且不回滚
    var merchantName = String(this.data.merchantName || '').trim();
    if (!merchantName) {
      wx.showToast({ title: '商户名称不能为空', icon: 'none' });
      return;
    }
    // 其它偏好为本地设置，保持原「即时生效 + 独立失败提示」行为不变；
    // 摊位名称（后端 merchant.name）严格「后端成功后才写入本地」。
    wx.setStorageSync('voiceDialect', this.data.voiceDialect);
    wx.setStorageSync('riskProfile', this.data.riskProfile);
    wx.setStorageSync('businessHours', this.data.businessHours);
    wx.setStorageSync('notificationEnabled', this.data.notificationEnabled);
    app.setCity(this.data.merchantCity);

    var self = this;
    var prefsPayload = {
      voice_dialect: this.data.voiceDialect,
      risk_profile: this.data.riskProfile,
      business_hours: this.data.businessHours,
      push_enabled: this.data.notificationEnabled,
      notification_enabled: this.data.notificationEnabled,
      merchant_city: this.data.merchantCity,
      daily_revenue_target: target,
    };
    // N7 F-04：两个 PUT 用 Promise.all 收敛，各自把失败转成结果对象，由统一
    // 收口处串行化提示——避免「偏好已保存」掩盖名称失败、也避免双 toast 竞争。
    var nameReq = app.request({ url: '/auth/me', method: 'PUT', data: { name: merchantName } })
      .then(function () { return { ok: true }; }, function (err) { return { ok: false, err: err }; });
    var prefsReq = app.request({ url: '/auth/me/preferences', method: 'PUT', data: prefsPayload })
      .then(function (saved) { return { ok: true, saved: saved }; }, function (err) { return { ok: false, err: err }; });

    Promise.all([nameReq, prefsReq]).then(function (res) {
      var nameOk = res[0].ok;
      var prefsOk = res[1].ok;
      var saved = res[1].saved;
      if (nameOk) {
        // 云端确认成功 → 才写本地 storage / globalData，杜绝「假成功、换设备回滚」
        wx.setStorageSync('merchantName', merchantName);
        app.globalData.merchantName = merchantName;
        self.setData({ nameSyncError: '' });
      }
      if (prefsOk && saved && saved.daily_revenue_target !== undefined) {
        wx.setStorageSync('dailyRevenueTarget_' + (app.getMerchantId() || 'anon'), target);
      }
      if (nameOk && prefsOk) {
        wx.showToast({ title: '设置已保存', icon: 'success' });
        return;
      }
      if (!nameOk) {
        // 名称失败优先：页面持久提示位（带重试入口），不再静默；不弹「偏好已保存」
        self.setData({
          nameSyncError: '摊位名称未同步到云端：' + nameErrDetail(res[0].err) +
            '。换设备 / 重新登录后仍会显示旧名，请点「重试名称同步」或稍后重存。'
        });
        wx.showToast({ title: '名称同步失败，见页面提示可重试', icon: 'none', duration: 3000 });
        return;
      }
      // 名称已成功、偏好失败：保留名称生效，明确提示偏好可重试
      var msg = (res[1].err && res[1].err.body &&
        (res[1].err.body.detail || res[1].err.body.message)) || '偏好保存失败，请重试';
      wx.showToast({ title: String(msg), icon: 'none', duration: 3000 });
    });
  },

  /** N7 F-04：名称云同步重试（持久提示位入口），成功后才写本地并清除提示。 */
  retryNameSync: function () {
    var merchantName = String(this.data.merchantName || '').trim();
    if (!merchantName) {
      wx.showToast({ title: '商户名称不能为空', icon: 'none' });
      return;
    }
    var self = this;
    app.request({ url: '/auth/me', method: 'PUT', data: { name: merchantName } })
      .then(function () {
        wx.setStorageSync('merchantName', merchantName);
        app.globalData.merchantName = merchantName;
        self.setData({ nameSyncError: '' });
        wx.showToast({ title: '名称已同步', icon: 'success' });
      })
      .catch(function (err) {
        self.setData({
          nameSyncError: '摊位名称仍未同步：' + nameErrDetail(err) + '。请检查网络后点「重试名称同步」。'
        });
        wx.showToast({ title: '同步失败，可再次重试', icon: 'none' });
      });
  },
});
