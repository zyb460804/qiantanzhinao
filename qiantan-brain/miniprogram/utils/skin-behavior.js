/**
 * 时段皮肤 Behavior — skin-behavior.js
 *
 * 收敛各页面重复的 resolveSkin → setData 皮肤样板。页面三种历史形态对应三个方法：
 *   this.applySkin(app.resolveSkin());          // data.skin = 'morning'|'noon'|'evening'（语义值）
 *   this.applySkinClass(app.resolveSkin());     // data.skinClass = 'skin-xxx'
 *   this.applySkinPrefixed(app.resolveSkin());  // data.skin = 'skin-xxx'（wxml 直接绑 {{skin}} 当 class）
 *
 * 有意不注入 data 初值、不内置 onShow 钩子：
 *  - 各页 data 字段名/初值不一（skin:'' / skin:'noon' / skinClass:'' / 无初值），
 *    Behavior 注入 data 会给无该字段的页面新增字段，破坏「行为零变化」约束；
 *  - 调用时机各页不同（onShow 首行 / onLoad），内置 onShow 会改变原调用时序。
 * 因此调用点留在页面 onShow/onLoad 原位置，仅替换 setData 语句本身。
 *
 * normalize 与页面旧 applySkin 逐字一致（app.resolveSkin 恒返回三值之一，
 * 该分支实为防御性兜底，保留以覆盖 globalData.skinManual 被外部写坏的极端情况）。
 */
function normalizeSkin(skin) {
  if (skin !== 'morning' && skin !== 'evening') return 'noon';
  return skin;
}

function getIsDark() {
  try {
    var app = getApp();
    return !!(app && app.globalData && app.globalData.theme === 'dark');
  } catch (e) {
    return false;
  }
}

function getElderMode() {
  try {
    var app = getApp();
    return !!(app && app.globalData && app.globalData.elderMode);
  } catch (e) {
    return false;
  }
}

function getReduceMotion() {
  try {
    var app = getApp();
    return !!(app && app.globalData && app.globalData.reduceMotion);
  } catch (e) {
    return false;
  }
}

module.exports = Behavior({
  methods: {
    /** data.skin = 语义皮肤值（pos / calendar / voice 形态） */
    applySkin: function (skin) {
      this.setData({ skin: normalizeSkin(skin), uiDark: getIsDark(), elderMode: getElderMode(), reduce: getReduceMotion() });
    },
    /** data.skinClass = 'skin-' + 语义皮肤值（skinClass 绑定形态） */
    applySkinClass: function (skin) {
      var norm = normalizeSkin(skin);
      this.setData({ skinClass: 'skin-' + norm, skin: norm, uiDark: getIsDark(), elderMode: getElderMode(), reduce: getReduceMotion() });
    },
    /** data.skin = 'skin-' + 语义皮肤值（skin 字段直接承载 class 形态） */
    applySkinPrefixed: function (skin) {
      this.setData({ skin: 'skin-' + normalizeSkin(skin), uiDark: getIsDark(), elderMode: getElderMode(), reduce: getReduceMotion() });
    },
    /** 快捷切换长辈大字关怀模式 */
    toggleElderMode: function () {
      try {
        var app = getApp();
        var haptic = require('./haptic');
        haptic.medium();
        var nextVal = app && typeof app.toggleElderMode === 'function' ? app.toggleElderMode() : !this.data.elderMode;
        this.setData({ elderMode: nextVal });
        wx.showToast({
          title: nextVal ? '已开启长辈大字关怀模式' : '已恢复标准界面模式',
          icon: 'none'
        });
        return nextVal;
      } catch (e) {
        return false;
      }
    },
  },
});
