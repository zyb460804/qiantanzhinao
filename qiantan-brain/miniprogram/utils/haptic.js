/**
 * 触觉反馈工具 — utils/haptic.js
 * 
 * 在摊主日常操作（按键点选、加入购物车、确认记账、收款结算）时提供微震动反馈。
 * 遵循系统「减少动效」与接口可用性兜底，失败静默。
 */

function shouldVibrate() {
  try {
    var app = getApp();
    if (app && app.globalData && app.globalData.reduceMotion) {
      return false;
    }
  } catch (e) {}
  return true;
}

function light() {
  if (!shouldVibrate()) return;
  try {
    if (typeof wx.vibrateShort === 'function') {
      wx.vibrateShort({ type: 'light', fail: function () {} });
    }
  } catch (e) {}
}

function medium() {
  if (!shouldVibrate()) return;
  try {
    if (typeof wx.vibrateShort === 'function') {
      wx.vibrateShort({ type: 'medium', fail: function () {} });
    }
  } catch (e) {}
}

function heavy() {
  if (!shouldVibrate()) return;
  try {
    if (typeof wx.vibrateShort === 'function') {
      wx.vibrateShort({ type: 'heavy', fail: function () {} });
    }
  } catch (e) {}
}

// 轻点：tab/分段选择切换（与 light 同级，语义化为「选中」）
function selection() {
  light();
}

// 成功确认：记账/复制/派发等动作完成反馈
function success() {
  medium();
}

module.exports = {
  light: light,
  medium: medium,
  heavy: heavy,
  selection: selection,
  success: success,
};
