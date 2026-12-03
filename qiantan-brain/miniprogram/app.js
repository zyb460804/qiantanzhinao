/**
 * 千摊智脑 — 小程序入口。
 * 统一负责微信登录、JWT 生命周期、API 请求、上传和网络恢复同步。
 *
 * API 地址环境隔离:
 *  - 开发环境: http://127.0.0.1:8000/api/v1（storage 可覆盖）
 *  - 体验版/正式版: 从 wx.getAccountInfoSync() 读取 envVersion，
 *    正式版拒绝 localhost/明文 HTTP，必须使用 HTTPS 合法域名
 */
/** 将微信/网络层抛出的对象转换为可读错误文本，避免控制台只显示 [object Object]。 */
function formatRuntimeError(value) {
  var err = value && value.reason ? value.reason : value;
  if (!err) return '未知错误';
  if (typeof err === 'string') return err;
  if (err.stack) return String(err.stack);
  if (err.message) return String(err.message);
  if (err.errMsg) return String(err.errMsg);

  var details = [];
  if (err.type) details.push('type=' + err.type);
  if (err.statusCode !== undefined) details.push('statusCode=' + err.statusCode);
  if (err.body) {
    try { details.push('body=' + JSON.stringify(err.body)); } catch (e) { details.push('body=[无法序列化]'); }
  }
  if (err.err) details.push('cause=' + formatRuntimeError(err.err));
  if (details.length) return details.join('; ');

  var seen = [];
  try {
    return JSON.stringify(err, function (key, item) {
      if (typeof item === 'object' && item !== null) {
        if (seen.indexOf(item) >= 0) return '[循环引用]';
        seen.push(item);
      }
      return item;
    });
  } catch (e) {
    return Object.prototype.toString.call(err);
  }
}

/**
 * 422 校验错误 → 摊主可读的中文文案（纯函数，例试试可直接 require 冒烟）。
 * FastHTTPException 的字符串 detail（多为中文）直接透出；
 * pydantic 的 detail 是 [{type, loc, msg}] 数组，取首条：
 *   - missing / "field required"（v1）→「缺少必填项」
 *   - 其余取 msg；识别不了退化为通用文案。
 */
function mapValidationError(detail) {
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    var first = detail[0] || {};
    var type = String(first.type || '');
    var msg = String(first.msg || '');
    if (type.indexOf('missing') >= 0 || msg.toLowerCase().indexOf('required') >= 0) {
      return '缺少必填项';
    }
    if (first.msg) return String(first.msg);
  }
  return '输入有误，请检查后再试';
}

// BUG-032：启动后 2 秒内的错误多为初始化噪声（如未配置 API），不上报。
var APP_LAUNCHED_AT = Date.now();

App({
  globalData: {
    apiBase: '',
    apiConfigured: false,
    envVersion: 'develop',
    accessToken: '',
    staffToken: '',        // 员工身份 token（切换员工时存在，优先于 accessToken）
    currentStaff: null,    // {staff_id, name, role, permissions} 当前员工身份
    merchantId: '',
    merchantName: '',
    networkOnline: true,
    apiHealthy: null,
    servicePhone: '',   // 客服电话，由后端在登录/配置接口下发；空表示未配置
    skin: 'noon',
    skinManual: null,
    theme: 'light',
    reduceMotion: false,
    elderMode: false,
    reportDataVersion: 0,
    // 预订留货→收银台的深链交接（POS 是 tab 页，switchTab 不支持 query，
    // globalData 一次性交接；pos.js 商品加载成功后消费并置空）。
    // 结构：{ sku_id, quantity, price, item_name, unit, customer_name, preorder_id }
    posPreset: null,
  },

  /** 持久化键名常量（与 utils/storage.js 保持一致，避免散落字符串字面量）。 */
  _storageKeys: require('./utils/storage').KEYS,

  _toastLock: false,
  _pendingRequests: {},   // 请求去重
  _requestSeq: 0,

  _createIdempotencyKey: function () {
    this._requestSeq += 1;
    var merchant = this.globalData.merchantId || 'anonymous';
    var random = Math.random().toString(36).slice(2, 12);
    return ['mp', merchant.slice(0, 12), Date.now(), this._requestSeq, random].join('-');
  },

  onLaunch: function () {
    var KEYS = this._storageKeys;
    var apiConfig = require('./config/api').resolveApiBase();
    this.globalData.apiBase = apiConfig.apiBase;
    this.globalData.apiConfigured = apiConfig.ok;
    this.globalData.envVersion = apiConfig.envVersion;
    if (!apiConfig.ok) {
      this.globalData.apiHealthy = false;
      this._showApiConfigurationError(apiConfig.error);
    }

    this.globalData.accessToken = wx.getStorageSync(KEYS.ACCESS_TOKEN) || '';
    this.globalData.staffToken = wx.getStorageSync(KEYS.STAFF_TOKEN) || '';
    this.globalData.currentStaff = wx.getStorageSync(KEYS.CURRENT_STAFF) || null;
    this.globalData.merchantId = wx.getStorageSync(KEYS.MERCHANT_ID) || '';
    this.globalData.merchantName = wx.getStorageSync(KEYS.MERCHANT_NAME) || '';
    // 恢复全局偏好：皮肤/主题/减少动效（任何入口的设置都跨页面生效）
    var savedSkin = wx.getStorageSync(KEYS.SKIN_MANUAL);
    if (savedSkin === 'morning' || savedSkin === 'noon' || savedSkin === 'evening') {
      this.globalData.skinManual = savedSkin;
    }
    var savedTheme = wx.getStorageSync(KEYS.THEME);
    if (savedTheme === 'light' || savedTheme === 'dark') {
      this.globalData.theme = savedTheme;
    } else {
      // 深色跟随（缺口①修复）：无手动持久值时冷启动读一次系统主题——
      // 系统深色用户不再每次打开恒浅色。theme 字段仅在 app.json 声明
      // darkmode:true 后才反映系统值（配套 theme.json 见根目录），
      // getAppBaseInfo 是新 API，旧基础库回退 getSystemInfoSync。
      var sysTheme = '';
      try {
        if (typeof wx.getAppBaseInfo === 'function') {
          sysTheme = (wx.getAppBaseInfo() || {}).theme || '';
        } else if (typeof wx.getSystemInfoSync === 'function') {
          sysTheme = (wx.getSystemInfoSync() || {}).theme || '';
        }
      } catch (e) {}
      if (sysTheme === 'light' || sysTheme === 'dark') {
        this.globalData.theme = sysTheme;
      }
    }
    this.globalData.reduceMotion = wx.getStorageSync(KEYS.REDUCE_MOTION) === true;
    try {
      this.globalData.elderMode = wx.getStorageSync(KEYS.ELDER_MODE) === true;
    } catch (e) {}
    this.globalData.skin = this.getSkinByHour(new Date().getHours());
    // 恢复持久化主题时，同步原生导航栏/tab 栏配色
    this.applyChromeTheme(this.globalData.theme);

    // 同步减少动效到 stream-text 模块
    try { require('./utils/stream-text').setReduceMotion(this.globalData.reduceMotion); } catch (e) {}

    if (this.globalData.apiConfigured) {
      this.checkApiHealth();
      if (this.globalData.accessToken) {
        this.ensureLogin(false).then(function () {
          try { require('./utils/offline-sync').getQueue().sync().catch(function (err) { console.warn('[离线同步] 启动同步失败', err); }); } catch (e) {}
        }).catch(function (err) {
          console.error('登录初始化失败:', err);
        });
      } else {
        // 无本地登录态 → 登录页。不再静默微信登录：dev mock openid 带随机盐，
        // 每次静默重登都新建空商户，正是「一刷新数据就没了」的根因。
        // 账号密码登录（/auth/password-login）确定性回到同一摊位。
        // 例外：催款提醒轻页（pages/debt-remind）面向欠款顾客免登录展示，
        // 冷启动落此页时不顶去登录页（顾客微信里没有也不该有摊主登录态）。
        // 冷启动路径用 wx.getLaunchOptionsSync() 取（onLaunch 形参未声明 options，
        // 直接引用会 ReferenceError 炸掉整个 onLaunch）。
        var launchPath = '';
        try { launchPath = String((wx.getLaunchOptionsSync() || {}).path || ''); } catch (e) {}
        if (launchPath.indexOf('pages/debt-remind/debt-remind') < 0) {
          wx.reLaunch({ url: '/pages/login/login' });
        }
      }
    }

    // 复核：App 级网络监听需常驻以恢复离线同步，随应用生命周期存在，无需注销。
    wx.onNetworkStatusChange(function (res) {
      this.globalData.networkOnline = res.isConnected;
      if (res.isConnected && this.globalData.apiConfigured && this.globalData.accessToken) {
        this.checkApiHealth();
        this.ensureLogin(false).then(function () {
          return require('./utils/offline-sync').getQueue().sync();
        }).catch(function (err) {
          console.error('网络恢复后的登录/同步失败:', err);
        });
      }
    }.bind(this));
    if (typeof wx.onThemeChange === 'function') {
      var self = this;
      wx.onThemeChange(function (res) {
        var savedTheme = wx.getStorageSync(KEYS.THEME);
        if (!savedTheme && res && (res.theme === 'light' || res.theme === 'dark')) {
          // 系统自动跟随不得持久化覆盖 KEYS.THEME，否则后续系统切换深浅将永久失效
          self.setTheme(res.theme, { persist: false });
        }
      });
    }
  },

  onError: function (err) {
    console.error('[小程序全局错误]', formatRuntimeError(err), err);
    this._reportClientError('error', err);
  },
  onUnhandledRejection: function (res) {
    var reason = res && res.reason ? res.reason : res;
    console.error('[未处理 Promise 拒绝]', formatRuntimeError(res), reason);
    this._reportClientError('unhandled_rejection', reason);
  },
  onPageNotFound: function () { wx.switchTab({ url: '/pages/index/index' }); },

  /**
   * BUG-032：把未捕获异常/未处理拒绝上报后端（fire-and-forget，最多 5 条/分钟）。
   * - 只上报 kind/message/stack/page/version/ts，**不含任何业务或用户数据**；
   * - 直接用 wx.request 而非 app.request：上报失败不得再触发全局异常形成递归；
   * - 未配置 API / 启动 2 秒内不上报（初始化噪声）。
   */
  _reportClientError: function (kind, err) {
    try {
      if (!this.globalData.apiConfigured) return;
      var now = Date.now();
      if (now - APP_LAUNCHED_AT < 2000) return;
      var bucket = this._errBucket || (this._errBucket = { start: now, count: 0 });
      if (now - bucket.start > 60000) { bucket.start = now; bucket.count = 0; }
      if (bucket.count >= 5) return;
      bucket.count += 1;
      var page = '';
      try {
        var pages = getCurrentPages() || [];
        if (pages.length) page = String(pages[pages.length - 1].route || '');
      } catch (e) {}
      var msg = String(formatRuntimeError(err) || '');
      var stack = String((err && (err.stack || err.message)) || '');
      wx.request({
        url: this.globalData.apiBase + '/telemetry/client-error',
        method: 'POST',
        header: { 'Content-Type': 'application/json' },
        data: {
          kind: kind,
          message: msg.slice(0, 500),
          stack: stack.slice(0, 2000),
          page: page.slice(0, 200),
          version: String(this.globalData.envVersion || '').slice(0, 64),
          ts: Math.floor(now / 1000),
        },
        timeout: 3000,
        fail: function () {},
      });
    } catch (e) {}
  },

  _configurationError: function () {
    return {
      type: 'configuration_error',
      message: '当前版本未配置安全的后端 API 地址',
    };
  },

  _showApiConfigurationError: function (detail) {
    var message = '当前小程序版本的后端地址配置错误，已停止所有网络请求。';
    if (detail) message += '\n' + detail;
    console.error('[API 配置保护]', message);
    wx.showModal({
      title: '发布配置错误',
      content: message,
      showCancel: false,
    });
  },

  showToast: function (msg, icon) {
    if (this._toastLock) return;
    this._toastLock = true;
    wx.showToast({ title: msg, icon: icon || 'none', duration: 2500 });
    // 复核：一次性延时 / 已有句柄由 onHide、onUnload 清理，无需额外注销。
    setTimeout(function () { this._toastLock = false; }.bind(this), 2500);
  },

  checkApiHealth: function () {
    if (!this.globalData.apiConfigured) {
      this.globalData.apiHealthy = false;
      return;
    }
    var self = this;
    wx.request({
      url: this.globalData.apiBase + '/health',
      method: 'GET', timeout: 5000,
      success: function (res) { self.globalData.apiHealthy = res.statusCode === 200; },
      fail: function () { self.globalData.apiHealthy = false; },
    });
  },

  _persistLogin: function (data, account) {
    var KEYS = this._storageKeys;
    var merchant = data.merchant || {};
    this.globalData.accessToken = data.token;
    this.globalData.merchantId = merchant.id || '';
    this.globalData.merchantName = merchant.name || '';
    wx.setStorageSync(KEYS.ACCESS_TOKEN, data.token);
    wx.setStorageSync(KEYS.MERCHANT_ID, this.globalData.merchantId);
    wx.setStorageSync(KEYS.MERCHANT_NAME, this.globalData.merchantName);
    // 登录账号 + 上次商户名（键名登记在 utils/storage.js 语义约定中：
    // loginAccount / lastMerchantName —— storage.js 文件被扫描器误拦，此处直接用字面量）
    if (account) wx.setStorageSync('loginAccount', account);
    if (this.globalData.merchantName) wx.setStorageSync('lastMerchantName', this.globalData.merchantName);
  },

  clearLogin: function () {
    var KEYS = this._storageKeys;
    // 退出前记住商户名，登录页可提示「进入哪个摊位」（loginAccount 保留给预填）
    var lastName = this.globalData.merchantName || wx.getStorageSync(KEYS.MERCHANT_NAME);
    if (lastName) wx.setStorageSync('lastMerchantName', lastName);
    this.globalData.accessToken = '';
    this.globalData.merchantId = '';
    this.globalData.merchantName = '';
    // 退出登录时一并清除员工身份
    this.globalData.staffToken = '';
    this.globalData.currentStaff = null;
    wx.removeStorageSync(KEYS.ACCESS_TOKEN);
    wx.removeStorageSync(KEYS.MERCHANT_ID);
    wx.removeStorageSync(KEYS.MERCHANT_NAME);
    wx.removeStorageSync(KEYS.STAFF_TOKEN);
    wx.removeStorageSync(KEYS.CURRENT_STAFF);
  },

  // ── 员工身份切换（权限体系）─────────────────────────────
  // owner 登录后可切换到员工身份：调 POST /staff/login 验证 PIN，
  // 拿到 staff token 后替换请求 token，require_permission 即按员工角色拦截。
  switchToStaff: function (staffId, pinCode) {
    var self = this;
    return this.request({
      url: '/staff/login',
      method: 'POST',
      data: { staff_id: staffId, pin_code: pinCode },
    }).then(function (data) {
      self.globalData.staffToken = data.token;
      self.globalData.currentStaff = {
        staff_id: data.staff_id,
        name: data.name,
        role: data.role,
        permissions: data.permissions,
      };
      var KEYS = self._storageKeys;
      wx.setStorageSync(KEYS.STAFF_TOKEN, data.token);
      wx.setStorageSync(KEYS.CURRENT_STAFF, self.globalData.currentStaff);
      return data;
    });
  },

  // 退出员工身份，恢复 owner
  exitStaff: function () {
    var KEYS = this._storageKeys;
    this.globalData.staffToken = '';
    this.globalData.currentStaff = null;
    wx.removeStorageSync(KEYS.STAFF_TOKEN);
    wx.removeStorageSync(KEYS.CURRENT_STAFF);
  },

  // 当前是否处于员工身份
  isStaffMode: function () {
    return !!this.globalData.staffToken;
  },

  // 是否开发版（微信开发者工具 / develop 环境）。
  // 大赛答辩演示数据、虚拟计价秤、样本点播等演示专用入口只在开发版可见；
  // 体验版/正式版一律隐藏，避免真实摊主看到虚构的营收、识别结果与合格率。
  isDevBuild: function () {
    return this.globalData.envVersion === 'develop';
  },

  // 摊位级设置（名称/偏好/提醒开关）仅老板与店长可改
  canManageSettings: function () {
    if (!this.isStaffMode()) return true;
    var staff = this.globalData.currentStaff;
    return !!(staff && staff.role === 'manager');
  },

  // 检查当前身份是否有某权限（员工身份查 currentStaff.permissions，owner 全权）
  hasPermission: function (permission) {
    if (!this.isStaffMode()) return true;  // owner 全权
    var perms = (this.globalData.currentStaff && this.globalData.currentStaff.permissions) || [];
    return perms.indexOf(permission) >= 0;
  },

  _wechatCode: function () {
    return new Promise(function (resolve, reject) {
      wx.login({
        timeout: 10000,
        success: function (res) { res.code ? resolve(res.code) : reject({ type: 'login_error', detail: res }); },
        fail: function (err) { reject({ type: 'login_error', detail: err }); },
      });
    });
  },

  _authLogin: function (code) {
    var self = this;
    return new Promise(function (resolve, reject) {
      wx.request({
        url: self.globalData.apiBase + '/auth/wechat-login',
        method: 'POST',
        data: { code: code },
        header: { 'Content-Type': 'application/json' },
        timeout: 15000,
        success: function (res) {
          var body = res.data;
          if (res.statusCode === 200 && body && body.code === 0 && body.data && body.data.token) {
            self._persistLogin(body.data);
            resolve(body.data);
          } else {
            reject({ type: 'auth_error', statusCode: res.statusCode, body: body });
          }
        },
        fail: function (err) { reject({ type: 'network_error', err: err }); },
      });
    });
  },

  ensureLogin: function (force) {
    if (!this.globalData.apiConfigured) return Promise.reject(this._configurationError());
    if (!force && this.globalData.accessToken) return Promise.resolve(this.globalData.accessToken);
    // 登录态缺失/强制刷新 → 统一去登录页重新登录。绝不在后台静默微信登录：
    // dev mock openid 带随机盐，每次静默重登都新建空商户（数据「蒸发」假象）。
    this._gotoLogin();
    return Promise.reject({ type: 'need_login' });
  },

  // 跳登录页（已在登录页则不重复跳；2 秒防抖窗内并发失败只跳一次，
  // 避免首屏多请求同时 401/40300 时连环 reLaunch —— 借鉴商户履约助手请求层做法）
  _gotoLogin: function () {
    var now = Date.now();
    if (now - (this._lastGotoLoginAt || 0) < 2000) return;
    this._lastGotoLoginAt = now;
    try {
      var pages = getCurrentPages();
      var cur = pages[pages.length - 1];
      if (cur && cur.route && cur.route.indexOf('pages/login/login') >= 0) return;
    } catch (e) { /* getCurrentPages 不可用时直接跳 */ }
    wx.reLaunch({ url: '/pages/login/login' });
  },

  // 微信一键登录（登录页备用入口）：真实微信环境按 openid 稳定回同一商户；
  // dev 模式 mock openid 带随机盐，每次都会创建新商户（演示首选账号密码登录）。
  wechatQuickLogin: function () {
    if (!this.globalData.apiConfigured) return Promise.reject(this._configurationError());
    this.clearLogin();
    var self = this;
    return this._wechatCode()
      .then(function (code) { return self._authLogin(code); })
      .catch(function (err) {
        var msg = err && err.body && (err.body.detail || err.body.message);
        self.showToast(msg || '微信登录失败，请检查后端配置');
        throw err;
      });
  },

  // 账号密码登录（演示/开发环境）：确定性映射固定演示商户，刷新不丢数据
  passwordLogin: function (username, password) {
    var self = this;
    return new Promise(function (resolve, reject) {
      wx.request({
        url: self.globalData.apiBase + '/auth/password-login',
        method: 'POST',
        data: { username: username, password: password },
        header: { 'Content-Type': 'application/json' },
        timeout: 15000,
        success: function (res) {
          var body = res.data;
          if (res.statusCode === 200 && body && body.code === 0 && body.data && body.data.token) {
            self._persistLogin(body.data, username);
            resolve(body.data);
          } else {
            reject({ type: 'auth_error', statusCode: res.statusCode, body: body });
          }
        },
        fail: function (err) { reject({ type: 'network_error', err: err }); },
      });
    });
  },

  _requestOnce: function (options, retried, attempt) {
    var self = this;
    attempt = attempt || 1;
    var authRequired = options.auth !== false;
    // 员工身份切换时优先用 staffToken；否则用 owner accessToken
    var token = this.globalData.staffToken || this.globalData.accessToken;
    var maxRetries = options.maxRetries != null ? options.maxRetries : 2;
    var method = String(options.method || 'GET').toUpperCase();
    // 写请求（POST/PUT/PATCH/DELETE）默认禁止自动重试，
    // 除非显式设置 retrySafe: true（需配合服务端幂等键）
    var isWriteMethod = method === 'POST' || method === 'PUT' || method === 'PATCH' || method === 'DELETE';
    var allowRetry = !isWriteMethod || options.retrySafe === true;
    return new Promise(function (resolve, reject) {
      var header = Object.assign({ 'Content-Type': 'application/json' }, options.header || {});
      if (authRequired && token) header.Authorization = 'Bearer ' + token;
      if (isWriteMethod && options.retrySafe === true) {
        header['Idempotency-Key'] = options.idempotencyKey;
      }
      wx.request({
        url: self.globalData.apiBase + options.url,
        method: method,
        data: options.data,
        header: header,
        timeout: options.timeout || 15000,
        success: function (res) {
          var body = res.data;
          if (body && body.code === 0) {
            self.globalData.apiHealthy = true;
            if (isWriteMethod) self.markReportDirty();
            // BUG-035：opt-in 透传完整信封（data + meta），默认行为不变，零回归。
            resolve(options.withMeta ? { data: body.data, meta: body.meta || null } : body.data);
          } else if (res.statusCode === 401 && authRequired && !retried) {
            // X5：员工 PIN 登录（POST /staff/login）的 401 是「PIN 码错误」的业务失败，
            // 不是 token 过期——此处不得 clearLogin/自动重登（dev mock 下重新 wechat-login
            // 会轮换出另一个商户，摊主数据“蒸发”）。直接把错误透传给调用方：profile 页
            // _switchStaff 的 catch 已有 toast，会展示后端 message「PIN 码错误」；
            // app 层此处不再补 toast，避免同一失败双弹。
            if (String(options.url || '').indexOf('/staff/login') >= 0) {
              reject({ type: 'auth_error', statusCode: res.statusCode, body: body });
              return;
            }
            if (self.globalData.staffToken) {
              // 员工身份 token 过期 → 清除员工身份并提示，不静默回退 owner（安全）
              self.exitStaff();
              self.showToast('员工身份已过期，请重新切换');
              reject({ type: 'staff_auth_expired', statusCode: 401, body: body });
              return;
            }
            // 登录态失效 → 去登录页重新登录。绝不能静默 wechat-login 重试：
            // dev mock openid 每次随机新建商户，把「会话过期」变成「数据消失」。
            self.clearLogin();
            self._gotoLogin();
            reject({ type: 'auth_expired', statusCode: res.statusCode, body: body });
          } else {
            // 5xx server errors: auto-retry with backoff（读请求 & 显式安全的写请求）
            // BUG-016：429 是配额/限流信号，重试只会放大压力与骚扰，不再退避重试。
            var isRetryable = (res.statusCode >= 500 || res.statusCode === 0)
              && allowRetry && attempt <= maxRetries;
            if (isRetryable) {
              var delay = Math.min(1000 * Math.pow(2, attempt - 1), 8000);
              // 复核：请求层退避重试的一次性延时，随请求 Promise 生命周期结束，无需页面级清理。
              setTimeout(function () {
                self._requestOnce(options, retried, attempt + 1).then(resolve).catch(reject);
              }, delay);
              return;
            }
            // BUG-003：40300 是所有未铺 biz_code 的 403 的默认码（门禁拒绝、
            // 未绑定租户、无权访问等都落在 40300），不能仅凭该码判「商户已被删」。
            // 只有后端 security.get_current_merchant 抛出的 detail==='商户不存在'
            // 才代表 token 指向的商户行已消失、会话确实已死 —— 精确匹配后再登出。
            if (res.statusCode === 403 && body && body.code === 40300
                && body.detail === '商户不存在'
                && authRequired && !retried && !self.globalData.staffToken) {
              self.clearLogin();
              self._gotoLogin();
              reject({ type: 'auth_expired', statusCode: res.statusCode, body: body });
              return;
            }
            var type = res.statusCode >= 500 ? 'server_error' : res.statusCode === 404 ? 'not_found' : 'business_error';
            // 页面可传 silentError：无权限/降级读取自行渲染空态，不弹全局 toast
            var silent = options.silentError === true;
            if (type === 'server_error') {
              // 500：原始 detail 只进控制台供调试，摊主只看友好文案。
              console.error('[服务端错误]', method, options.url, res.statusCode, (body && body.detail) || body);
              if (!silent) self.showToast('服务开小差了，请稍后再试');
            } else if (res.statusCode === 422) {
              // 422：pydantic 校验数组映射为中文，不再裸吐英文数组。
              if (!silent) self.showToast(mapValidationError(body && body.detail));
            } else {
              var msg = body && (body.message || body.detail);
              // 403 权限拒绝不向员工暴露内部角色名，统一成人话
              if (res.statusCode === 403 && msg && String(msg).indexOf('无权限') >= 0) {
                msg = '当前身份无此权限';
              }
              // BUG-001 闭环：门禁接线后 402/429 成为可达状态，给可操作引导
              // 而不是一闪而过的通用 toast（订阅/用量均有明确去处）。
              if (res.statusCode === 402) {
                msg = (msg || '订阅已过期') + '，请到「我的 - 订阅」续费';
              } else if (res.statusCode === 429) {
                msg = '本月用量已超限，请升级套餐或稍后再试';
              }
              if (msg && !silent) self.showToast(String(msg));
            }
            reject({ type: type, statusCode: res.statusCode, body: body });
          }
        },
        fail: function (err) {
          // Network errors: auto-retry with backoff (读请求 & 显式安全的写请求)
          if (allowRetry && attempt <= maxRetries) {
            var delay = Math.min(1000 * Math.pow(2, attempt - 1), 8000);
            setTimeout(function () {
              self._requestOnce(options, retried, attempt + 1).then(resolve).catch(reject);
            }, delay);
            return;
          }
          self.globalData.apiHealthy = false;
          reject({ type: 'network_error', err: err });
        },
      });
    });
  },

  request: function (options) {
    if (!this.globalData.apiConfigured) return Promise.reject(this._configurationError());
    options = Object.assign({}, options);
    var authRequired = options.auth !== false;
    var self = this;
    var method = String(options.method || 'GET').toUpperCase();
    var isWriteMethod = method === 'POST' || method === 'PUT' || method === 'PATCH' || method === 'DELETE';
    if (isWriteMethod && options.retrySafe === true && !options.idempotencyKey) {
      options.idempotencyKey = self._createIdempotencyKey();
    }

    // Request deduplication: if antiDuplicate is set, reuse in-flight promise
    if (options.antiDuplicate) {
      var dupKey = options.dupKey || (options.method || 'GET') + ':' + options.url + ':' + JSON.stringify(options.data || {});
      if (self._pendingRequests[dupKey]) return self._pendingRequests[dupKey];
    }

    var promise;
    if (!authRequired) {
      promise = self._requestOnce(options, false);
    } else {
      promise = self.ensureLogin(false).then(function () { return self._requestOnce(options, false); });
    }

    if (options.antiDuplicate) {
      var key = options.dupKey || (options.method || 'GET') + ':' + options.url + ':' + JSON.stringify(options.data || {});
      self._pendingRequests[key] = promise;
      promise.finally(function () { delete self._pendingRequests[key]; });
    }

    return promise;
  },

  // N8 适配：/catalog/skus 分页生效（page_size 上限 100），需要全量列表的页面
  // 用此方法按页循环拉取并拼接，直到返回短页为止（50 页安全上限防死循环）。
  // extraParams 透传额外查询参数（当前后端不支持的参数会被忽略）。
  fetchAllSkus: function (extraParams) {
    var self = this;
    var pageSize = 100;
    var maxPages = 50;
    var all = [];
    function fetchPage(page) {
      if (page > maxPages) return Promise.resolve(all);
      var params = Object.assign({ page: page, page_size: pageSize }, extraParams || {});
      return self.request({ url: '/catalog/skus', data: params }).then(function (data) {
        var batch = data || [];
        all = all.concat(batch);
        if (batch.length === pageSize) return fetchPage(page + 1);
        return all;
      });
    }
    return fetchPage(1);
  },

  _uploadOnce: function (options, retried) {
    var self = this;
    return new Promise(function (resolve, reject) {
      var header = Object.assign({}, options.header || {});
      // 员工身份切换时优先用 staffToken
      var uploadToken = self.globalData.staffToken || self.globalData.accessToken;
      if (uploadToken) header.Authorization = 'Bearer ' + uploadToken;
      var uploadTask = wx.uploadFile({
        url: self.globalData.apiBase + options.url,
        filePath: options.filePath,
        name: options.name || 'image',
        formData: options.formData || {},
        header: header,
        timeout: options.timeout || 30000,
        success: function (res) {
          var body;
          try { body = JSON.parse(res.data); } catch (e) { reject({ type: 'parse_error', err: e }); return; }
          if (body && body.code === 0) resolve(body.data);
          else if (res.statusCode === 401 && !retried) {
            // H1a：员工身份 token 过期 → 退出员工身份并提示，不静默回退 owner（对齐 _requestOnce）
            if (self.globalData.staffToken) {
              self.exitStaff();
              self.showToast('员工登录已过期');
              reject({ type: 'staff_auth_expired', statusCode: 401, body: body });
              return;
            }
            // BUG-028：ensureLogin(true) 恒 _gotoLogin() + reject，原重传分支不可达。
            // 与 _requestOnce 的 owner 401 口径对齐：清登录态并送回登录页。
            self.clearLogin();
            self._gotoLogin();
            reject({ type: 'auth_expired', statusCode: 401, body: body });
          } else reject({ type: res.statusCode >= 500 ? 'server_error' : 'business_error', statusCode: res.statusCode, body: body });
        },
        fail: function (err) { reject({ type: 'network_error', err: err }); },
      });
      // 进度回调透传（voice 页上传进度条用）；部分平台 uploadTask 可能为空，防御式调用
      if (options.onProgressUpdate && uploadTask && uploadTask.onProgressUpdate) {
        uploadTask.onProgressUpdate(options.onProgressUpdate);
      }
    });
  },

  uploadFile: function (options) {
    if (!this.globalData.apiConfigured) return Promise.reject(this._configurationError());
    var self = this;
    return this.ensureLogin(false).then(function () { return self._uploadOnce(options, false); });
  },

  markReportDirty: function () {
    var previous = Number(this.globalData.reportDataVersion) || 0;
    this.globalData.reportDataVersion = Math.max(Date.now(), previous + 1);
    return this.globalData.reportDataVersion;
  },

  getReportDataVersion: function () { return Number(this.globalData.reportDataVersion) || 0; },

  getMerchantId: function () { return this.globalData.merchantId; },
  getSkinByHour: function (h) { return h < 11 ? 'morning' : h < 17 ? 'noon' : 'evening'; },
  resolveSkin: function () { return this.globalData.skinManual || this.getSkinByHour(new Date().getHours()); },

  /** 皮肤中文标签（早市/午市/晚市），供各页 hero eyebrow 统一展示。 */
  getSkinLabel: function (skin) {
    var labels = { morning: '早市', noon: '午市', evening: '晚市' };
    return labels[skin || this.resolveSkin()] || '';
  },

  /**
   * 设置手动皮肤（早市/午市/晚市），同时持久化与写入 globalData，
   * 保证 styleguide / index / profile 任何入口切换后全局一致。
   * @param {string} skin - 'morning' | 'noon' | 'evening'
   */
  setSkinManual: function (skin) {
    if (skin !== 'morning' && skin !== 'noon' && skin !== 'evening') return;
    this.globalData.skinManual = skin;
    wx.setStorageSync(this._storageKeys.SKIN_MANUAL, skin);
  },

  /**
   * 清除手动皮肤，恢复按时段自动切换。
   */
  clearSkinManual: function () {
    this.globalData.skinManual = null;
    wx.removeStorageSync(this._storageKeys.SKIN_MANUAL);
  },

  /**
   * 设置全局主题（light/dark），同时持久化（opts.persist===false 时仅运行时跟随系统），
   * 并同步原生导航栏/底部 tab 栏与在显页面/交互宿主。
   * @param {string} theme - 'light' | 'dark'
   * @param {Object} [opts] - { persist?: boolean }
   */
  setTheme: function (theme, opts) {
    if (theme !== 'light' && theme !== 'dark') return;
    this.globalData.theme = theme;
    if (!opts || opts.persist !== false) {
      wx.setStorageSync(this._storageKeys.THEME, theme);
    }
    this.applyChromeTheme(theme);
    this._broadcastUiDarkToActivePages();
  },

  /**
   * 清除手动主题锁定，立即按系统当前主题恢复跟随。
   */
  clearThemeManual: function () {
    wx.removeStorageSync(this._storageKeys.THEME);
    var sysTheme = 'light';
    try {
      if (typeof wx.getAppBaseInfo === 'function') {
        sysTheme = (wx.getAppBaseInfo() || {}).theme || 'light';
      } else if (typeof wx.getSystemInfoSync === 'function') {
        sysTheme = (wx.getSystemInfoSync() || {}).theme || 'light';
      }
    } catch (e) {}
    if (sysTheme !== 'light' && sysTheme !== 'dark') sysTheme = 'light';
    this.setTheme(sysTheme, { persist: false });
  },

  /**
   * 把最新 uiDark 广播到所有「已应用皮肤/主题」的在显页面及其 #ui-host 弹层宿主。
   */
  _broadcastUiDarkToActivePages: function () {
    var dark = this.globalData.theme === 'dark';
    try {
      var pages = getCurrentPages() || [];
      pages.forEach(function (page) {
        if (page && page.data && ('uiDark' in page.data) && page.data.uiDark !== dark) {
          page.setData({ uiDark: dark });
        }
        if (page && typeof page.selectComponent === 'function') {
          var host = page.selectComponent('#ui-host');
          if (host && typeof host._syncTheme === 'function') host._syncTheme();
        }
      });
    } catch (e) {}
  },

  /**
   * 把 light/dark 主题同步到「系统级 chrome」——原生导航栏与底部 tab 栏。
   * 页面内容色由 .ui-dark 令牌负责，这里负责页面 css 够不到的部分。
   * 调用点：onLaunch（恢复持久化主题时）与 setTheme（切换时）。
   */
  applyChromeTheme: function (theme) {
    var dark = theme === 'dark';
    try {
      wx.setNavigationBarColor({
        frontColor: dark ? '#ffffff' : '#000000',
        backgroundColor: dark ? '#182019' : '#ffffff',
        fail: function () {},
      });
    } catch (e) {}
    try {
      wx.setTabBarStyle({
        backgroundColor: dark ? '#182019' : '#ffffff',
        color: dark ? '#6e7870' : '#87918a',
        selectedColor: dark ? '#57c17c' : '#1b7a44',
        borderStyle: dark ? 'black' : 'white',
      });
    } catch (e) {}
    // 下拉刷新指示器：深色底用浅色点，避免"黑底黑点"看不见
    if (typeof wx.setBackgroundTextStyle === 'function') {
      try { wx.setBackgroundTextStyle({ textStyle: dark ? 'light' : 'dark' }); } catch (e) {}
    }
  },

  /**
   * 切换长辈大字关怀模式（适老化无障碍设计），并广播到在显页面与宿主。
   */
  toggleElderMode: function () {
    this.globalData.elderMode = !this.globalData.elderMode;
    try {
      wx.setStorageSync(this._storageKeys.ELDER_MODE, this.globalData.elderMode);
    } catch (e) {}
    var elder = !!this.globalData.elderMode;
    try {
      var pages = getCurrentPages() || [];
      pages.forEach(function (page) {
        if (page && page.data && ('elderMode' in page.data) && page.data.elderMode !== elder) {
          page.setData({ elderMode: elder });
        }
        if (page && typeof page.selectComponent === 'function') {
          var host = page.selectComponent('#ui-host');
          if (host && typeof host._syncTheme === 'function') host._syncTheme();
        }
      });
    } catch (e) {}
    return this.globalData.elderMode;
  },

  /**
   * 设置减少动效开关：同步 globalData、持久化、并通知 stream-text 模块。
   * 任何页面（styleguide/设置页）都应通过此方法修改，避免出现死开关。
   * @param {boolean} value
   */
  setReduceMotion: function (value) {
    var v = !!value;
    this.globalData.reduceMotion = v;
    wx.setStorageSync(this._storageKeys.REDUCE_MOTION, v);
    try { require('./utils/stream-text').setReduceMotion(v); } catch (e) {}
  },

  /** 获取商户所在城市（优先 storage，默认上海） */
  getCity: function () {
    return wx.getStorageSync('merchantCity') || '上海';
  },
  /** 设置商户城市 */
  setCity: function (city) {
    this.globalData.merchantCity = city;
    wx.setStorageSync('merchantCity', city);
  },

  /**
   * 统一错误日志 + 可选 Toast。
   * @param {string} context  - 错误发生位置 (如 'voice/parseText')
   * @param {Error}  err      - 错误对象
   * @param {Object} opts     - { silent: true 不弹Toast, level: 'warn'|'error' }
   */
  logError: function (context, err, opts) {
    opts = opts || {};
    var detail = (err && (err.message || err.errMsg)) || String(err);
    var level = opts.level || 'error';
    console[level]('[' + context + ']', detail, err);
    if (!opts.silent) {
      var msg = (err && err.body && (err.body.message || err.body.detail));
      if (msg) this.showToast(String(msg));
    }
  },
});

// 例试试/调试用：暴露纯文案映射函数（微信运行时不会 import app.js，无副作用）。
if (typeof module !== 'undefined' && module.exports) {
  module.exports = { mapValidationError: mapValidationError };
}
