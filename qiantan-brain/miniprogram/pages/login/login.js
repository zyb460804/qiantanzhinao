/** 登录页 — 账号密码登录（演示：admin/admin123），微信一键登录备用 */
var app = getApp();

Page({
  data: {
    username: '',
    password: '',
    submitting: false,
    error: '',
    stallName: '',   // 上次登录的摊位名，提示「进入哪个摊位」
  },

  onUnload: function () {

    // 统一清理本页可能存在的 timer 句柄与网络监听（utils/page-cleanup）

    require('../../utils/page-cleanup').cleanup(this);

  },


  onLoad: function () {
    this.setData({ showDemoHint: this._isDevEnv() });
    this.setData({ uiDark: app.globalData.theme === 'dark', elderMode: !!app.globalData.elderMode, reduce: !!(app.globalData && app.globalData.reduceMotion) });
    // 已有登录态（重编译后 storage 保留）→ 直接进首页，不困在登录页
    if (app.globalData.accessToken) {
      wx.switchTab({ url: '/pages/index/index' });
      return;
    }
    // 与「我的」页身份保持一致：提示将进入的摊位 + 预填上次账号
    this.setData({
      stallName: wx.getStorageSync('lastMerchantName') || '',
      username: wx.getStorageSync('loginAccount') || '',
    });
  },

  onShow: function () {
    this.setData({ uiDark: app.globalData.theme === 'dark', elderMode: !!app.globalData.elderMode, reduce: !!(app.globalData && app.globalData.reduceMotion) });
  },

  onField: function (e) {
    var patch = {};
    patch[e.currentTarget.dataset.field] = e.detail.value;
    patch.error = '';
    this.setData(patch);
  },

  // 修复（MOD-100）：演示账号提示仅开发版（develop）展示——后端 password-login
  // 仅 development/test+debug 环境可用，生产/体验版展示明文凭据会误导主路径
  _isDevEnv: function () {
    try {
      var info = wx.getAccountInfoSync();
      return info && info.miniProgram && info.miniProgram.envVersion === 'develop';
    } catch (e) { return false; }
  },

  submit: function () {
    var self = this;
    if (this.data.submitting) return;
    var username = (this.data.username || '').trim();
    var password = this.data.password || '';
    if (!username || !password) {
      this.setData({ error: '请输入账号和密码' });
      return;
    }
    this.setData({ submitting: true, error: '' });
    app.passwordLogin(username, password).then(function (data) {
      wx.showToast({ title: '欢迎回来，' + (data.merchant && data.merchant.name || '摊主'), icon: 'none' });
      wx.switchTab({ url: '/pages/index/index' });
    }).catch(function (err) {
      var msg = err && err.body && (err.body.detail || err.body.message);
      var text = err && err.type === 'network_error'
        ? '连不上服务，请确认后端已启动'
        : (msg || '登录失败，请重试');
      self.setData({ submitting: false, error: text });
    });
  },

  quickWechat: function () {
    var self = this;
    if (this.data.submitting) return;
    this.setData({ submitting: true, error: '' });
    app.wechatQuickLogin().then(function (data) {
      wx.showToast({ title: '已登录 ' + (data.merchant && data.merchant.name || ''), icon: 'none' });
      wx.switchTab({ url: '/pages/index/index' });
    }).catch(function (err) {
      // BUG-038：原来只复位 submitting，页面无任何兜底；补错误文案展示
      var msg = err && err.body && (err.body.detail || err.body.message);
      self.setData({ submitting: false, error: msg || '微信快捷登录失败，请重试' });
    });
  },
});
