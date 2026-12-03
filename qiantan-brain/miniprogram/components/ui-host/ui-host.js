/**
 * 交互宿主 v6.0 —— 全站唯一弹层挂载点
 * ---------------------------------------------------------------------------
 * 页面 WXML 末尾只需：<ui-host id="ui-host" />
 * 所有弹层由 utils/ui.js 通过 page.selectComponent('#ui-host') 转发到本组件。
 *
 * 设计要点：
 *  - 根节点一律 wx:if，data 中 show 默认 false → 离线渲染器不会输出任何节点，
 *    34 页视觉走查产物保持干净。
 *  - 弹层容器用 TDesign（t-dialog / t-popup / t-date-time-picker），
 *    视觉样式全部引用项目 L1 令牌，不写裸色值。
 *  - 每个异步方法都把 resolve 存在实例上，取消/关闭一定会 resolve，绝不悬挂。
 */
'use strict';

function normalizeDate(v) {
  if (Array.isArray(v)) return v.join('-');
  if (v && typeof v === 'object') return String(v.value || '');
  return v == null ? '' : String(v);
}

function resolveDateModeAndFormat(mode, format) {
  var m = mode || 'date';
  var pickerMode = m;
  var defaultFormat = 'YYYY-MM-DD';
  if (m === 'month') {
    pickerMode = 'month';
    defaultFormat = 'YYYY-MM';
  } else if (m === 'year') {
    pickerMode = 'year';
    defaultFormat = 'YYYY';
  } else if (m === 'time') {
    pickerMode = [null, 'minute'];
    defaultFormat = 'HH:mm';
  } else if (m === 'date-time' || m === 'minute') {
    pickerMode = 'minute';
    defaultFormat = 'YYYY-MM-DD HH:mm';
  } else {
    pickerMode = 'date';
    defaultFormat = 'YYYY-MM-DD';
  }
  return { mode: pickerMode, format: format || defaultFormat };
}

Component({
  options: { multipleSlots: true, addGlobalClass: true },

  data: {
    // 主题同步：宿主挂在页面根 view 之外（拿不到 .ui-dark / .mode-elder 的作用域），
    // 所以自己读 globalData 并把等价 class 挂到包裹层上，深色与大字模式才不会漏掉弹层。
    uiDark: false,
    elderMode: false,
    reduce: false,
    dialog: { show: false },
    list: { show: false },
    date: { show: false }
  },

  pageLifetimes: {
    show: function () { this._syncTheme(); }
  },

  lifetimes: {
    attached: function () { this._syncTheme(); },
    detached: function () { this._finish(null); }
  },

  methods: {
    _syncTheme: function () {
      var app = null;
      try { app = getApp(); } catch (e) { app = null; }
      var g = (app && app.globalData) || {};
      var next = { uiDark: g.theme === 'dark', elderMode: !!g.elderMode, reduce: !!g.reduceMotion };
      var cur = this.data;
      if (cur.uiDark !== next.uiDark || cur.elderMode !== next.elderMode || cur.reduce !== next.reduce) {
        this.setData(next);
      }
    },

    _finish: function (value) {
      var r = this._resolve;
      this._resolve = null;
      this._kind = '';
      this.setData({
        'dialog.show': false,
        'list.show': false,
        'date.show': false
      });
      if (r) r(value);
    },

    _open: function (kind, patch) {
      var self = this;
      this._finishQuiet();
      this._inputValue = null;
      this._syncTheme();
      return new Promise(function (resolve) {
        self._resolve = resolve;
        self._kind = kind;
        var d = {};
        d[kind] = Object.assign({}, patch, { show: true });
        d['dialog.show'] = kind === 'dialog';
        d['list.show'] = kind === 'list';
        d['date.show'] = kind === 'date';
        self.setData(d);
      });
    },

    // 和 _finish 的区别：不触发 resolve，避免新弹层把上一个 Promise 提前结束
    _finishQuiet: function () {
      var r = this._resolve;
      this._resolve = null;
      if (r) r(null);
      this._kind = '';
    },

    /* ------------------------------ 对外 API ------------------------------ */

    alert: function (o) {
      return this._open('dialog', {
        title: o.title || '提示',
        content: o.content || '',
        confirmBtn: { content: o.confirmText || '知道了', theme: 'primary' },
        cancelBtn: '',
        input: false,
        inputValue: '',
        inputPlaceholder: '',
        inputType: 'text'
      });
    },

    confirm: function (o) {
      return this._open('dialog', {
        title: o.title || '请确认',
        content: o.content || '',
        confirmBtn: { content: o.confirmText || '确定', theme: 'primary' },
        cancelBtn: { content: o.cancelText || '取消', theme: 'light' },
        input: false,
        inputValue: '',
        inputPlaceholder: '',
        inputType: 'text'
      });
    },

    danger: function (o) {
      var content = o.content || '';
      if (o.consequence) content += '\n\n' + o.consequence;
      return this._open('dialog', {
        title: o.title || '请确认',
        content: content,
        confirmBtn: { content: o.confirmText || '确认删除', theme: 'danger' },
        cancelBtn: { content: o.cancelText || '再想想', theme: 'light' },
        input: false,
        inputValue: '',
        inputPlaceholder: '',
        inputType: 'text'
      });
    },

    prompt: function (o) {
      return this._open('dialog', {
        title: o.title || '请输入',
        content: o.content || '',
        confirmBtn: { content: o.confirmText || '确定', theme: 'primary' },
        cancelBtn: { content: o.cancelText || '取消', theme: 'light' },
        input: true,
        inputValue: String(o.value == null ? '' : o.value),
        inputPlaceholder: o.placeholder || '',
        inputType: o.inputType || 'text'
      });
    },

    choose: function (o) {
      return this._open('list', {
        mode: 'action',
        title: o.title || '请选择',
        items: (o.items || []).map(function (it, i) {
          return { index: i, label: it.label, value: it.value, hint: it.hint || '', danger: !!it.danger };
        }),
        allItems: (o.items || []).map(function (it, i) {
          return { index: i, label: it.label, value: it.value, hint: it.hint || '', danger: !!it.danger };
        }),
        searchable: false,
        keyword: ''
      });
    },

    pickFrom: function (o) {
      return this._open('list', {
        mode: 'single',
        title: o.title || '请选择',
        items: (o.options || []).map(function (it, i) {
          return { index: i, label: it.label, value: it.value, hint: it.hint || '', danger: false };
        }),
        allItems: (o.options || []).map(function (it, i) {
          return { index: i, label: it.label, value: it.value, hint: it.hint || '', danger: false };
        }),
        searchable: o.searchable !== false,
        keyword: ''
      });
    },

    pickDate: function (o) {
      var self = this;
      var pad = function (n) { return String(n).padStart(2, '0'); };
      var fmt = function (d) {
        return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate());
      };
      var now = new Date();
      var d = new Date(now.getTime() + 8 * 3600 * 1000); // CST 日界
      var monday = new Date(d.getTime() - ((d.getUTCDay() + 6) % 7) * 86400000);
      var lastMonth = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() - 1, 1));

      var cfg = resolveDateModeAndFormat(o.mode, o.format);
      if (o.quick === false) {
        return this._open('date', {
          value: normalizeDate(o.value), mode: cfg.mode, format: cfg.format, title: o.title || '选择日期'
        });
      }

      var raw = [
        { label: '今天', value: fmt(d), hint: fmt(d) },
        { label: '昨天', value: fmt(new Date(d.getTime() - 86400000)), hint: '' },
        { label: '本周一', value: fmt(monday), hint: '' },
        { label: '上月', value: lastMonth.getUTCFullYear() + '-' + pad(lastMonth.getUTCMonth() + 1), hint: '' },
        { label: '自定义日期', value: '__custom__', hint: '打开日历' }
      ];
      var items = raw.map(function (it, i) {
        return { index: i, label: it.label, value: it.value, hint: it.hint, danger: false };
      });
      return this._open('list', {
        mode: 'date', title: o.title || '选择日期',
        items: items, allItems: items, searchable: false, keyword: ''
      }).then(function (r) {
        if (!r) return null;
        if (r.value !== '__custom__') return r.value;
        return self._open('date', {
          value: normalizeDate(o.value), mode: cfg.mode, format: cfg.format, title: o.title || '选择日期'
        });
      });
    },

    /* ------------------------------ 事件处理 ------------------------------ */

    onDialogInput: function (e) {
      this._inputValue = e.detail.value;
    },

    onDialogConfirm: function () {
      if (this.data.dialog && this.data.dialog.input) {
        var v = this._inputValue == null ? this.data.dialog.inputValue : this._inputValue;
        this._inputValue = null;
        this._finish(String(v));
      } else {
        this._finish(true);
      }
    },

    onDialogCancel: function () {
      this._inputValue = null;
      this._finish(this._kind === 'dialog' && this.data.dialog && this.data.dialog.input ? null : false);
    },

    onListSearch: function (e) {
      var kw = String(e.detail.value || '').trim();
      var all = this.data.list.allItems || [];
      this.setData({
        'list.keyword': kw,
        'list.items': kw ? all.filter(function (it) {
          return String(it.label).indexOf(kw) >= 0;
        }) : all
      });
    },

    onListTap: function (e) {
      var i = Number(e.currentTarget.dataset.i);
      var it = (this.data.list.items || [])[i];
      if (!it) return;
      this._finish({ index: it.index, label: it.label, value: it.value, danger: !!it.danger });
    },

    onListCancel: function () { this._finish(null); },

    onListVisibleChange: function (e) {
      if (e && e.detail && e.detail.visible === false && this.data.list && this.data.list.show) {
        this._finish(null);
      }
    },

    onDateQuick: function (e) {
      var key = e.currentTarget.dataset.key;
      var now = new Date();
      var d = new Date(now.getTime() + 8 * 3600 * 1000);
      var pad = function (n) { return String(n).padStart(2, '0'); };
      var y = d.getUTCFullYear(), m = d.getUTCMonth() + 1, day = d.getUTCDate();
      var out = y + '-' + pad(m) + '-' + pad(day);
      if (key === 'yesterday') {
        var prev = new Date(d.getTime() - 86400000);
        out = prev.getUTCFullYear() + '-' + pad(prev.getUTCMonth() + 1) + '-' + pad(prev.getUTCDate());
      } else if (key === 'week') {
        var first = new Date(d.getTime() - ((d.getUTCDay() + 6) % 7) * 86400000);
        out = first.getUTCFullYear() + '-' + pad(first.getUTCMonth() + 1) + '-' + pad(first.getUTCDate());
      } else if (key === 'lastMonth') {
        var lm = new Date(Date.UTC(y, m - 2, 1));
        out = lm.getUTCFullYear() + '-' + pad(lm.getUTCMonth() + 1);
      }
      this._finish(out);
    },

    onDateConfirm: function (e) {
      var out = normalizeDate(e && e.detail && e.detail.value);
      var fmtStr = (this.data.date && this.data.date.format) || 'YYYY-MM-DD';
      if (fmtStr === 'YYYY-MM-DD' && /^\d{4}-\d{2}-\d{2}\s/.test(out)) {
        out = out.slice(0, 10);
      } else if (fmtStr === 'YYYY-MM' && /^\d{4}-\d{2}/.test(out)) {
        out = out.slice(0, 7);
      }
      this._finish(out);
    },

    onDateCancel: function () { this._finish(null); },

    toast: function (o) {
      try { wx.showToast({ title: o.message || '', icon: o.icon || 'none', duration: o.duration || 2000 }); } catch (e) {}
      return Promise.resolve();
    },
    loading: function (o) {
      try { wx.showLoading({ title: o.title || '处理中', mask: true }); } catch (e) {}
      return Promise.resolve();
    },
    hideLoading: function () {
      try { wx.hideLoading(); } catch (e) {}
      return Promise.resolve();
    }
  }
});
