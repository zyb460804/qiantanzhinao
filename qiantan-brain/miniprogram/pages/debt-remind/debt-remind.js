/**
 * 催款提醒落地页 — 顾客点开摊主「催一催」分享卡看到的轻页（免登录）。
 *
 * 背景：分享卡原 path 落 /pages/index/index?remind=1，但首页不读 remind，
 * 且顾客微信无摊主登录态时 app.onLaunch 直接 reLaunch 登录页——顾客看到的
 * 是摊主的账号密码页。本页只做静态展示，零请求、不依赖登录。
 */
var skinBehavior = require('../../utils/skin-behavior');

Page({
  behaviors: [skinBehavior],

  data: {
    customerName: '',
    amountText: '',
    valid: false,
    skinClass: '',
    uiDark: false,
    elderMode: false,
    reduce: false
  },

  _syncTheme: function () {
    try {
      var app = getApp();
      if (this.applySkinClass) {
        this.applySkinClass(app && app.resolveSkin ? app.resolveSkin() : 'noon');
      }
    } catch (e) {}
  },

  onLoad: function (options) {
    this._syncTheme();
    // 参数来自分享卡 path（摊主侧构造），仅作展示：截断防超长、金额归一，
    // 不回传任何服务端
    var rawName = String((options && options.name) || '');
    if (/%[0-9A-Fa-f]{2}/.test(rawName)) {
      try { rawName = decodeURIComponent(rawName); } catch (e) {}
    }
    var rawAmt = String((options && options.amount) || '');
    if (/%[0-9A-Fa-f]{2}/.test(rawAmt)) {
      try { rawAmt = decodeURIComponent(rawAmt); } catch (e) {}
    }
    var name = rawName.trim().slice(0, 20);
    var amount = Number(rawAmt || 0);
    var valid = !!(name && isFinite(amount) && amount > 0);
    this.setData({
      customerName: name,
      amountText: valid ? amount.toFixed(2) : '',
      valid: valid
    });
  },

  onShow: function () {
    this._syncTheme();
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },

  copyAmountText: function () {
    var data = this.data;
    if (!data.valid) return;
    wx.setClipboardData({
      data: data.customerName + ' 欠款 ' + data.amountText + ' 元',
      success: function () { wx.showToast({ title: '已复制', icon: 'success' }); }
    });
  }
});
