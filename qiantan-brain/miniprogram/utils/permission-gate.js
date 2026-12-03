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
  // 立即开启 mask 遮罩阻断所有用户交互触摸，消除窗口期内的误触与越权操作
  wx.showToast({ title: '当前身份无此权限', icon: 'none', mask: true, duration: 1500 });
  var pages = typeof getCurrentPages === 'function' ? getCurrentPages() : [];
  var top = pages.length ? pages[pages.length - 1] : null;
  var selfRoute = top ? top.route : '';
  if (top && typeof top.setData === 'function') {
    top.setData({ permissionDenied: true, loading: false });
  }
  var fired = false;
  setTimeout(function () {
    if (fired) return;
    fired = true;
    var cur = typeof getCurrentPages === 'function' ? getCurrentPages() : [];
    var curTop = cur.length ? cur[cur.length - 1] : null;
    if (!curTop || curTop.route !== selfRoute) return; // 当前页已不是触发 guard 的页，放弃回退
    wx.navigateBack({
      delta: 1,
      fail: function () {
        wx.switchTab({ url: fallbackTab || '/pages/index/index' });
      },
    });
  }, 400);
  return false;
}

module.exports = {
  allowed: allowed,
  guard: guard,
};
