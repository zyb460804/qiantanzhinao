/**
 * 页面级权限门（员工身份）。
 * 目录/我的页已按权限隐藏入口，但深链（顾问建议、分享、历史栈）仍可直达受限页；
 * 这些页面在 onShow 调 guard，无权限时提示并回退，避免落在一屏 403/空白。
 */

function allowed(required, staffMode, hasPermission) {
  if (!staffMode) return true;
  var keys = Array.isArray(required) ? required : [required];
  return keys.some(function (k) { return hasPermission(k); });
}

function guard(required, fallbackTab) {
  var app = getApp();
  if (allowed(required, app.isStaffMode(), app.hasPermission.bind(app))) return true;
  wx.showToast({ title: '当前身份无此权限', icon: 'none' });
  setTimeout(function () {
    wx.navigateBack({
      delta: 1,
      fail: function () {
        wx.switchTab({ url: fallbackTab || '/pages/index/index' });
      },
    });
  }, 700);
  return false;
}

module.exports = {
  allowed: allowed,
  guard: guard,
};
