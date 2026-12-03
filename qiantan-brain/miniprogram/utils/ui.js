/**
 * 千摊统一交互层 v6.0
 * ---------------------------------------------------------------------------
 * 目标：页面不再直接调用 wx.showModal / wx.showActionSheet / <picker>。
 * 所有弹层、选择、反馈统一走本模块；页面只需在 WXML 末尾挂一行：
 *
 *     <ui-host id="ui-host" />
 *
 * 实现策略（重要）：
 *   1. 优先把请求转发给当前页面的 #ui-host 组件实例（内部用 TDesign 组件渲染，
 *      视觉由「鲜 · 晨光菜市」令牌驱动，支持危险项标红、业务后果文案、输入型弹窗）。
 *   2. 找不到宿主（例如 QA 离线渲染器、组件尚未挂载、分包热更新中）时，
 *      自动降级到微信原生 API，保证业务永不中断。降级路径只存在于本文件，
 *      pages 与各个子包下不再出现任何 wx.showModal / wx.showActionSheet。
 *
 * 所有异步方法统一返回 Promise，替换成本 = 改一行调用 + 把 success 回调改成 .then。
 * 本文件保持 CommonJS（项目页面全部使用 require），不引入任何 ESM 依赖。
 */
'use strict';

// 危险确认的主按钮色。JS 侧无法读取 CSS 变量，此值与 --tomato 对齐。
var DANGER_COLOR = '#d93a2b';

function host() {
  try {
    var pages = typeof getCurrentPages === 'function' ? getCurrentPages() : [];
    var page = pages && pages[pages.length - 1];
    if (page && typeof page.selectComponent === 'function') {
      return page.selectComponent('#ui-host');
    }
  } catch (e) { /* 降级 */ }
  return null;
}

function via(method, opts) {
  var h = host();
  if (h && typeof h[method] === 'function') {
    try { return h[method](opts || {}); } catch (e) { /* 降级 */ }
  }
  return fallback(method, opts || {});
}

function safeModal(options, onResult) {
  return new Promise(function (resolve) {
    var done = false;
    function finish(v) { if (!done) { done = true; resolve(v); } }
    try {
      options.success = function (r) { finish(onResult(r || {})); };
      options.fail = function () { finish(false); };
      options.complete = function () { finish(false); };
      wx.showModal(options);
    } catch (e) { finish(false); }
  });
}

function fallback(method, o) {
  switch (method) {
    case 'alert':
      return safeModal({
        title: o.title || '提示', content: o.content || '',
        showCancel: false, confirmText: o.confirmText || '知道了'
      }, function () { return true; });

    case 'confirm':
    case 'danger':
      return safeModal({
        title: o.title || '请确认',
        content: (o.consequence ? o.content + '\n\n' + o.consequence : (o.content || '')),
        confirmText: o.confirmText || '确定',
        cancelText: o.cancelText || '取消',
        confirmColor: method === 'danger' ? DANGER_COLOR : undefined
      }, function (r) { return !!r.confirm; });

    case 'prompt':
      return new Promise(function (resolve) {
        var done = false;
        function finish(v) { if (!done) { done = true; resolve(v); } }
        try {
          wx.showModal({
            title: o.title || '请输入', content: String(o.value == null ? '' : o.value),
            editable: true, placeholderText: o.placeholder || '',
            confirmText: o.confirmText || '确定', cancelText: o.cancelText || '取消',
            success: function (r) { finish(r.confirm ? String(r.content || '') : null); },
            fail: function () { finish(null); },
            complete: function () { finish(null); }
          });
        } catch (e) { finish(null); }
      });

    case 'choose':
      return new Promise(function (resolve) {
        var done = false;
        function finish(v) { if (!done) { done = true; resolve(v); } }
        var items = o.items || [];
        try {
          wx.showActionSheet({
            itemList: items.map(function (it) { return it.label; }),
            success: function (r) {
              var it = items[r.tapIndex] || {};
              finish({ index: r.tapIndex, label: it.label, value: it.value, danger: !!it.danger });
            },
            fail: function () { finish(null); },
            complete: function () { finish(null); }
          });
        } catch (e) { finish(null); }
      });

    case 'pickDate':
    case 'pickFrom':
      // 真机上宿主一定存在；此分支仅用于离线渲染器等无组件上下文的场景。
      return Promise.resolve(null);

    case 'toast':
      try { wx.showToast({ title: o.message || o.title || '', icon: o.icon || 'none', duration: o.duration || 2000 }); } catch (e) {}
      return Promise.resolve();

    case 'loading':
      try { wx.showLoading({ title: o.title || '处理中', mask: true }); } catch (e) {}
      return Promise.resolve();

    case 'hideLoading':
      try { wx.hideLoading(); } catch (e) {}
      return Promise.resolve();

    default:
      return Promise.resolve(null);
  }
}

var ui = {
  /** 普通信息提示，单按钮。resolve(true) */
  alert: function (o) { return via('alert', o); },

  /** 二选一确认。resolve(boolean) */
  confirm: function (o) { return via('confirm', o); },

  /** 危险确认：红主按钮 + 业务后果文案。resolve(boolean)
   *  { title, content, consequence, confirmText } —— consequence 建议必填。 */
  danger: function (o) { return via('danger', o); },

  /** 输入型弹窗。resolve(string|null)，取消返回 null。
   *  { title, content, placeholder, value, inputType, confirmText } */
  prompt: function (o) { return via('prompt', o); },

  /** 底部动作面板。resolve({ index, label, value, danger }|null)
   *  { title, items: [{ label, value, hint, danger }] } */
  choose: function (o) { return via('choose', o); },

  /** 日期/时间选择，带快捷 chips。resolve(string|null)
   *  { value, mode: 'date'|'time'|'date-time', quick } */
  pickDate: function (o) { return via('pickDate', o); },

  /** 单项选择，支持搜索。resolve({ label, value }|null)
   *  { title, options: [{ label, value }], value, searchable } */
  pickFrom: function (o) { return via('pickFrom', o); },

  /** 轻反馈 */
  toast: function (o) { return via('toast', typeof o === 'string' ? { message: o } : o); },
  loading: function (o) { return via('loading', typeof o === 'string' ? { title: o } : (o || {})); },
  hideLoading: function () { return via('hideLoading', {}); }
};

module.exports = ui;
