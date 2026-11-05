/**
 * 今日特价牌 — 一分钟做好今天的叫卖牌
 *
 * 纯本地工具页（调研：摆摊收银类产品的「促销算价/叫卖」刚需）：
 *   编辑模式：手输或从商品目录带出（品名/原价/特价/单位），条目可删可清空；
 *   展示模式：全屏大字牌，字号对老年摊主友好，摊在摊位上给顾客看。
 * 存储：qiantan_promo_board（本地，字面量键，见 utils/storage 约定说明）。
 */
var app = getApp();
var skinBehavior = require('../../utils/skin-behavior');

var STORE_KEY = 'qiantan_promo_board';

Page({
  behaviors: [skinBehavior],

  data: {
    mode: 'edit',           // edit | show
    items: [],              // [{name, orig, promo, unit, saveText}]
    form: { name: '', orig: '', promo: '', unit: '斤' },
    units: ['斤', '份', '把', '盒', '斤半'],
    unitIndex: 0,
    pickerNames: [],        // 商品目录候选
    showCount: 0,
  },

  onLoad: function () {
    // 修复（MOD-54）：接皮肤行为（同 regulars）
    this.applySkinClass(app.resolveSkin());
    this._load();
    this._loadCatalog();
  },

  onShow: function () {
    this.applySkinClass(app.resolveSkin());
  },

  _load: function () {
    var saved = [];
    try { saved = wx.getStorageSync(STORE_KEY) || []; } catch (e) {}
    this.setData({ items: this._decorate(saved) });
  },

  _persist: function (items) {
    try {
      wx.setStorageSync(STORE_KEY, (items || []).map(function (it) {
        return { name: it.name, orig: it.orig, promo: it.promo, unit: it.unit };
      }));
    } catch (e) {}
  },

  _decorate: function (raw) {
    return (raw || []).filter(function (it) { return it && it.name && it.promo; }).map(function (it) {
      var orig = parseFloat(it.orig) || 0;
      var promo = parseFloat(it.promo) || 0;
      var save = orig > promo ? Math.round((orig - promo) * 10) / 10 : 0;
      return {
        name: String(it.name).slice(0, 12),
        orig: it.orig, promo: it.promo, unit: it.unit || '',
        origNum: orig, promoNum: promo,
        saveText: save > 0 ? (save % 1 === 0 ? String(save) : save.toFixed(1)) : '',
      };
    });
  },

  _loadCatalog: function () {
    var self = this;
    // 无尾斜杠（其余页面口径一致，避免 307 重连多一跳）；后端参数名是 page_size 不是 limit
    app.request({ url: '/catalog/skus', data: { page: 1, page_size: 50 } })
      .then(function (data) {
        var list = (data && (data.items || data)) || [];
        var names = list.map(function (s) { return s.name || s.sku_name; }).filter(Boolean);
        self.setData({ pickerNames: names.slice(0, 50) });
      })
      .catch(function () { /* 目录拉不到就纯手输 */ });
  },

  onField: function (e) {
    var f = e.currentTarget.dataset.field;
    var patch = {};
    patch['form.' + f] = e.detail.value;
    this.setData(patch);
  },

  onUnitChange: function (e) {
    this.setData({ unitIndex: Number(e.detail.value) || 0 });
  },

  onPickSku: function (e) {
    var idx = Number(e.detail.value) || 0;
    var name = this.data.pickerNames[idx];
    if (!name) return;
    this.setData({ 'form.name': name });
  },

  addItem: function () {
    var f = this.data.form;
    var name = (f.name || '').trim();
    var promo = parseFloat(f.promo);
    var orig = parseFloat(f.orig);
    if (!name) { wx.showToast({ title: '写上品名', icon: 'none' }); return; }
    if (!(promo > 0)) { wx.showToast({ title: '特价要大于 0', icon: 'none' }); return; }
    // 修复（MOD-89）：同名条目重复上牌会造成 wx:key=name 冲突（渲染复用异常）
    var dup = this.data.items.some(function (it) { return it.name === name; });
    if (dup) { wx.showToast({ title: '「' + name + '」已在牌上，请先删除旧条目', icon: 'none' }); return; }
    // 修复（MOD-90）：特价高于原价时牌面「划线原价 ¥3 · 特价 ¥5」自相矛盾
    if (orig > 0 && promo >= orig) { wx.showToast({ title: '特价应低于原价', icon: 'none' }); return; }
    var items = this.data.items.concat([{ name: name, orig: f.orig, promo: f.promo, unit: this.data.units[this.data.unitIndex] }]);
    var decorated = this._decorate(items);
    this._persist(decorated);
    this.setData({ items: decorated, form: { name: '', orig: '', promo: '', unit: this.data.units[this.data.unitIndex] } });
  },

  removeItem: function (e) {
    var idx = e.currentTarget.dataset.index;
    var items = this.data.items.filter(function (_, i) { return i !== idx; });
    this._persist(items);
    this.setData({ items: items });
  },

  clearAll: function () {
    var self = this;
    if (!this.data.items.length) return;
    wx.showModal({
      title: '清空特价牌',
      content: '今天的条目都会清掉，确定吗？',
      confirmColor: '#d93a2b',
      success: function (res) {
        if (!res.confirm) return;
        self._persist([]);
        self.setData({ items: [] });
      },
    });
  },

  enterShow: function () {
    if (!this.data.items.length) { wx.showToast({ title: '先加一条特价', icon: 'none' }); return; }
    this.setData({ mode: 'show', showCount: this.data.items.length });
    wx.setNavigationBarColor && wx.setNavigationBarColor({ frontColor: '#ffffff', backgroundColor: '#14502e' });
  },

  exitShow: function () {
    this.setData({ mode: 'edit' });
    wx.setNavigationBarColor && wx.setNavigationBarColor({ frontColor: '#000000', backgroundColor: '#ffffff' });
  },
});
