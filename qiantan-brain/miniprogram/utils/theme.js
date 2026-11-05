/**
 * 时段皮肤工具 — theme.js
 *
 * 统一 morning/noon/evening 三档皮肤逻辑,
 * 避免在各页面中重复 getSkinByHour / resolveSkin / applySkin。
 *
 * 使用方式:
 *   var Theme = require('../../utils/theme');
 *   Page({ onShow: function () { Theme.apply(this); } });
 */

var app = null;

/**
 * 根据小时返回时段皮肤名称。
 */
function getSkinByHour(h) {
  if (h < 11) return 'morning';
  if (h < 17) return 'noon';
  return 'evening';
}

/**
 * 获取当前的语义皮肤 (手动 > 自动)。
 */
function resolveSkin() {
  if (!app) app = getApp();
  var manual = app.globalData.skinManual;
  // 与 app.resolveSkin（app.js）同口径：三档手动皮肤都认，noon 不能漏
  if (manual === 'morning' || manual === 'noon' || manual === 'evening') return manual;
  return getSkinByHour(new Date().getHours());
}

/**
 * 获取时段问候语。
 */
function getGreeting() {
  var h = new Date().getHours();
  if (h < 5 || h >= 22) return '夜深了';
  if (h < 11) return '早上好';
  if (h < 18) return '下午好';
  return '晚上好';
}

/**
 * 将皮肤应用到页面 (一站式: 设置 skin + skinClass + uiDark)。
 * 调用方式: Theme.apply(this) — 在 Page 的 onShow 中调用。
 * 同时把深浅主题同步到原生导航栏与 tabBar（在 tab 页上下文里调用才生效，
 * 因此放这里而不是 app.setTheme——每个 tab 页 onShow 都会兜底刷新一次）。
 */
function apply(pageInstance) {
  var skin = resolveSkin();
  var dark = app.globalData.theme === 'dark';
  var elder = !!(app.globalData && app.globalData.elderMode);
  // BUG-010：把 reduceMotion 一并 patch 到页面 data，供根节点
  // {{reduce ? 'reduce-motion' : ''}} 接线，让「减少动效」开关真正生效。
  // 不能用 @media（wxss_lint 禁用、设计系统 §六 明禁），只能走 JS + 类名。
  var reduce = !!(app.globalData && app.globalData.reduceMotion);
  var patch = { skin: skin, uiDark: dark, elderMode: elder, reduce: reduce };
  if (pageInstance.setData) {
    // 兼容 skinClass 字段
    try { patch.skinClass = 'skin-' + skin; } catch (e) {}
    pageInstance.setData(patch);
  }
  // 原生 chrome 跟随深浅主题（失败静默：非 tab 页调 setTabBarStyle 会 fail）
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
      fail: function () {},
    });
  } catch (e) {}
  // 下拉刷新指示器随主题反色
  if (typeof wx.setBackgroundTextStyle === 'function') {
    try { wx.setBackgroundTextStyle({ textStyle: dark ? 'light' : 'dark' }); } catch (e) {}
  }
  return skin;
}

module.exports = {
  getSkinByHour: getSkinByHour,
  resolveSkin: resolveSkin,
  getGreeting: getGreeting,
  apply: apply,
};
