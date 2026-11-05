/**
 * 摊位设置 — 从「我的」页面拆出的独立设置页
 * 基础信息 + 建议偏好 + 皮肤主题
 */
var app = getApp();
var Theme = require('../../utils/theme');

// 旧存储值 → 权威方言键（与 voice.js _dialectAliases、后端 DIALECT_MAP 兼容键对齐）
var DIALECT_ALIASES = { sichuanese: 'sichuan', shanghainese: 'mandarin', southwest: 'mandarin' };
function normalizeDialect(code) {
  if (!code) return 'mandarin';
  return DIALECT_ALIASES[code] || code;
}

Page({
  data: {
    skinClass: '',
    // 基础信息
    merchantName: '',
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
    stallQrError: '',
  },

  stopMaskTap: function () {},

  onShow: function () {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限修改摊位设置', icon: 'none' });
      setTimeout(function () {
        wx.navigateBack({ fail: function () { wx.switchTab({ url: '/pages/index/index' }); } });
      }, 700);
      return;
    }
    this.applySkin();
    // 同步本地手动皮肤选择（用于"皮肤主题"单选回显）
    this.setData({ skinManual: app.globalData.skinManual || 'auto' });
    this.loadSettings();
    this.loadStallCode();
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
    this.setData({ showStallQRModal: true, stallQrError: '', stallQrImageUrl: '', stallQrLoading: true });
    if (!self.data.stallCode) this.loadStallCode();
    var token = app.globalData.accessToken;
    wx.downloadFile({
      url: app.globalData.apiBase + '/pos/customer-stall-code/qrcode',
      header: token ? { Authorization: 'Bearer ' + token } : {},
      success: function (res) {
        self.setData({ stallQrImageUrl: res.tempFilePath, stallQrLoading: false });
      },
      fail: function () {
        self.setData({
          stallQrLoading: false,
          stallQrError: '二维码生成失败：需在环境变量 CUSTOMER_QR_BASE_URL 配置备案域名后重试'
        });
      }
    });
  },

  closeStallQR: function () {
    this.setData({ showStallQRModal: false, stallQrError: '' });
  },

  saveStallQR: function () {
    var self = this;
    if (!self.data.stallQrImageUrl) {
      wx.showToast({ title: '二维码尚未就绪', icon: 'none' });
      return;
    }
    wx.saveImageToPhotosAlbum({
      filePath: self.data.stallQrImageUrl,
      success: function () {
        wx.showToast({ title: '已保存到相册，可打印张贴', icon: 'success' });
      },
      fail: function () {
        wx.showModal({
          title: '需要授权', content: '请允许保存图片到相册，用于打印顾客点单二维码。',
          success: function (m) { if (m.confirm) wx.openSetting(); }
        });
      }
    });
  },

  rotateStallCode: function () {
    if (!app.canManageSettings()) {
      wx.showToast({ title: '当前身份无权限轮换点单码', icon: 'none' });
      return;
    }
    var self = this;
    wx.showModal({
      title: '轮换点单码',
      content: '旧二维码将立即失效（贴过的旧海报扫码会提示无效），并生成新码。确定轮换？',
      confirmColor: '#d93a2b',
      success: function (r) {
        if (!r.confirm) return;
        app.request({ url: '/pos/customer-stall-code/reset', method: 'POST', data: {} })
          .then(function (data) {
            self.setData({ stallCode: data.code, showStallQRModal: false, stallQrError: '' });
            wx.showToast({ title: '点单码已轮换', icon: 'success' });
          })
          .catch(function (err) {
            wx.showToast({ title: (err.body && err.body.detail) || '轮换失败', icon: 'none' });
          });
      }
    });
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
    }).catch(function () { /* 后端同步失败时使用本地设置，静默处理 */ });
  },

  onNameChange: function (e) { this.setData({ merchantName: e.detail.value }); },
  onDailyTargetInput: function (e) { this.setData({ dailyTarget: e.detail.value }); },
  onRiskChange: function (e) { this.setData({ riskProfile: e.detail.value }); },
  onDialectChange: function (e) {
    var index = Number(e.detail.value) || 0;
    this.setData({ dialectIndex: index, voiceDialect: this.data.dialectValues[index] });
  },
  onBusinessHoursChange: function (e) {
    var index = Number(e.detail.value) || 0;
    this.setData({ hoursIndex: index, businessHours: this.data.hoursValues[index] });
  },
  onCityChange: function (e) {
    var index = Number(e.detail.value) || 0;
    this.setData({ cityIndex: index, merchantCity: this.data.cityOptions[index] });
  },
  onNotificationToggle: function () {
    // 与「我的」页推送开关同源：后端读 preferences.push_enabled 决定是否下发订阅消息；
    // 实际能否收到还取决于用户在订阅授权弹窗里是否选择「允许」。
    this.setData({ notificationEnabled: !this.data.notificationEnabled });
  },
  /** 皮肤手动切换：morning/noon/evening/auto */
  onSkinChange: function (e) {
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
    wx.setStorageSync('merchantName', merchantName);
    wx.setStorageSync('voiceDialect', this.data.voiceDialect);
    wx.setStorageSync('riskProfile', this.data.riskProfile);
    wx.setStorageSync('businessHours', this.data.businessHours);
    wx.setStorageSync('notificationEnabled', this.data.notificationEnabled);
    app.setCity(this.data.merchantCity);
    app.globalData.merchantName = merchantName;
    // 同步摊位名称到后端 merchant.name 字段（之前只写本地 storage 导致换设备丢失）
    app.request({
      url: '/auth/me', method: 'PUT',
      data: { name: merchantName },
    }).then(function () {}).catch(function () { /* 名称更新失败不阻塞偏好保存 */ });
    // 推送偏好到后端（跨设备同步）；成功才提示已保存，失败明确报错
    var self = this;
    app.request({
      url: '/auth/me/preferences', method: 'PUT',
      data: {
        voice_dialect: this.data.voiceDialect,
        risk_profile: this.data.riskProfile,
        business_hours: this.data.businessHours,
        push_enabled: this.data.notificationEnabled,
        notification_enabled: this.data.notificationEnabled,
        merchant_city: this.data.merchantCity,
        daily_revenue_target: target,
      },
    }).then(function (saved) {
      var targetSaved = !!(saved && saved.daily_revenue_target !== undefined);
      if (targetSaved) wx.setStorageSync('dailyRevenueTarget_' + (app.getMerchantId() || 'anon'), target);
      wx.showToast({
        title: targetSaved ? '偏好已保存' : '偏好已保存；每日目标需重启后端',
        icon: targetSaved ? 'success' : 'none',
      });
    }).catch(function (err) {
      var msg = (err && err.body && (err.body.detail || err.body.message)) || '偏好保存失败，请重试';
      wx.showToast({ title: String(msg), icon: 'none' });
    });
  },
});
