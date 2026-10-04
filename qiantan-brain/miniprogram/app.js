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
    reportDataVersion: 0,
    purchaseDraft: null,   // 采购草稿缓存（advisor/calendar 写入，purchase 页消费）
  },

  /** 持久化键名常量（与 utils/storage.js 保持一致，避免散落字符串字面量）。 */
  _storageKeys: require('./utils/storage').KEYS,

  _toastLock: false,
  _loginPromise: null,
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
    }
    this.globalData.reduceMotion = wx.getStorageSync(KEYS.REDUCE_MOTION) === true;
    this.globalData.skin = this.getSkinByHour(new Date().getHours());
    // 恢复持久化主题时，同步原生导航栏/tab 栏配色
    this.applyChromeTheme(this.globalData.theme);

    // 同步减少动效到 stream-text 模块
    try { require('./utils/stream-text').setReduceMotion(this.globalData.reduceMotion); } catch (e) {}

    if (this.globalData.apiConfigured) {
      this.checkApiHealth();
      this.ensureLogin(false).then(function () {
        try { require('./utils/offline-sync').getQueue().sync().catch(function () {}); } catch (e) {}
      }).catch(function (err) {
        console.error('登录初始化失败:', err);
      });
    }

    wx.onNetworkStatusChange(function (res) {
      this.globalData.networkOnline = res.isConnected;
      if (res.isConnected && this.globalData.apiConfigured) {
        this.checkApiHealth();
        this.ensureLogin(false).then(function () {
          return require('./utils/offline-sync').getQueue().sync();
        }).catch(function (err) {
          console.error('网络恢复后的登录/同步失败:', err);
        });
      }
    }.bind(this));
  },

  onError: function (err) { console.error('[小程序全局错误]', formatRuntimeError(err), err); },
  onUnhandledRejection: function (res) { console.error('[未处理 Promise 拒绝]', formatRuntimeError(res), res && (res.reason || res)); },
  onPageNotFound: function () { wx.switchTab({ url: '/pages/index/index' }); },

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

  _persistLogin: function (data) {
    var KEYS = this._storageKeys;
    var merchant = data.merchant || {};
    this.globalData.accessToken = data.token;
    this.globalData.merchantId = merchant.id || '';
    this.globalData.merchantName = merchant.name || '';
    wx.setStorageSync(KEYS.ACCESS_TOKEN, data.token);
    wx.setStorageSync(KEYS.MERCHANT_ID, this.globalData.merchantId);
    wx.setStorageSync(KEYS.MERCHANT_NAME, this.globalData.merchantName);
  },

  clearLogin: function () {
    var KEYS = this._storageKeys;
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
    if (this._loginPromise) return this._loginPromise;
    if (force) this.clearLogin();
    var self = this;
    this._loginPromise = this._wechatCode()
      .then(function (code) { return self._authLogin(code); })
      .then(function (data) { return data.token; })
      .catch(function (err) {
        var msg = err && err.body && (err.body.detail || err.body.message);
        self.showToast(msg || '登录失败，请检查微信及后端配置');
        throw err;
      })
      .finally(function () { self._loginPromise = null; });
    return this._loginPromise;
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
            resolve(body.data);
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
            self.ensureLogin(true).then(function () {
              return self._requestOnce(options, true, attempt);
            }).then(resolve).catch(reject);
          } else {
            // 5xx server errors: auto-retry with backoff（读请求 & 显式安全的写请求）
            var isRetryable = (res.statusCode >= 500 || res.statusCode === 0 || res.statusCode === 429)
              && allowRetry && attempt <= maxRetries;
            if (isRetryable) {
              var delay = Math.min(1000 * Math.pow(2, attempt - 1), 8000);
              setTimeout(function () {
                self._requestOnce(options, retried, attempt + 1).then(resolve).catch(reject);
              }, delay);
              return;
            }
            var type = res.statusCode >= 500 ? 'server_error' : res.statusCode === 404 ? 'not_found' : 'business_error';
            if (type === 'server_error') {
              // 500：原始 detail 只进控制台供调试，摊主只看友好文案。
              console.error('[服务端错误]', method, options.url, res.statusCode, (body && body.detail) || body);
              self.showToast('服务开小差了，请稍后再试');
            } else if (res.statusCode === 422) {
              // 422：pydantic 校验数组映射为中文，不再裸吐英文数组。
              self.showToast(mapValidationError(body && body.detail));
            } else {
              var msg = body && (body.message || body.detail);
              if (msg) self.showToast(String(msg));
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
            self.ensureLogin(true).then(function () { return self._uploadOnce(options, true); }).then(resolve).catch(reject);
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
   * 设置全局主题（light/dark），同时持久化，并同步原生导航栏/底部 tab 栏。
   * @param {string} theme - 'light' | 'dark'
   */
  setTheme: function (theme) {
    if (theme !== 'light' && theme !== 'dark') return;
    this.globalData.theme = theme;
    wx.setStorageSync(this._storageKeys.THEME, theme);
    this.applyChromeTheme(theme);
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
