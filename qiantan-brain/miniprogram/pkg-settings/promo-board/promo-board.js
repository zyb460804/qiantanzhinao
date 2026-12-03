/**
 * 今日特价牌 — 一分钟做好今天的叫卖牌
 *
 * 核心升级 (Milestone 4 · Node 9):
 *   1. 智能临期折价阶梯算法 (applyLadderTier)：
 *      - 18:00 暮市8折 (下班高峰 · 促动销保毛利)
 *      - 20:00 晚市6折 (客流回落 · 深度折价去库存)
 *      - 21:00 打烊甩卖 (临期出清 · 保本底线绝不隔夜)
 *   2. 沙盘双向联动：onShow 自动检查 qiantan_sandbox_promo_sync 并导入测算项。
 *   3. 离线 Canvas 2D 导出高对比度叫卖小票/海报图片。
 *   4. 全屏大字牌展示模式，符合菜市现场 5 米外远视人机工学。
 */
var app = getApp();
var ui = require('../../utils/ui');
var haptic = require('../../utils/haptic');
var skinBehavior = require('../../utils/skin-behavior');
var storage = require('../../utils/storage');

var STORE_KEY = storage.KEYS.PROMO_BOARD || 'qiantan_promo_board';

/**
 * 梯级折价算法函数
 * @param {Object} item 商品条目
 * @param {number} tierId 梯级编号 (1|2|3)
 * @returns {Object} 更新后的商品条目
 */
function applyLadderToItem(item, tierId) {
  var orig = Number(item.origNum != null ? item.origNum : item.orig) || 0;
  if (orig <= 0) return item;
  var cost = Number(item.costPrice) || 0;
  var effCost = Number(item.breakevenPrice) || cost;
  var clearance = Number(item.clearanceBreakeven) || 0;

  var promo = orig;
  if (tierId === 1) {
    // 18:00 8折：保有效成本
    promo = Math.max(Math.round(orig * 0.8 * 10) / 10, effCost > 0 ? effCost : 0.1, 0.1);
  } else if (tierId === 2) {
    // 20:00 6折：保晚市出清底线
    var minLimit = Math.max(clearance > 0 ? clearance : (effCost * 0.7), 0.1);
    promo = Math.max(Math.round(orig * 0.6 * 10) / 10, minLimit > 0 ? minLimit : 0.1, 0.1);
  } else if (tierId === 3) {
    // 21:00 临期甩卖：若保本线为0则任意甩卖(打3.5折)，否则直锚保本价
    if (clearance <= 0 && effCost > 0) {
      promo = Math.max(Math.round(orig * 0.35 * 10) / 10, 0.1);
    } else if (clearance > 0) {
      promo = Math.max(Math.round(clearance * 10) / 10, 0.1);
    } else {
      promo = Math.max(Math.round(orig * 0.4 * 10) / 10, 0.1);
    }
  }

  // 特价不能高于原价
  if (promo >= orig) promo = Math.max(Math.round((orig - 0.5) * 10) / 10, 0.1);
  var save = Math.round((orig - promo) * 10) / 10;

  return Object.assign({}, item, {
    promo: promo.toFixed(1),
    promoNum: promo,
    saveText: save > 0 ? (save % 1 === 0 ? String(save) : save.toFixed(1)) : '',
    ladderTier: tierId
  });
}

Page({
  behaviors: [skinBehavior],

  data: {
    mode: 'edit',           // edit | show
    items: [],              // [{name, orig, promo, unit, saveText, costPrice, ...}]
    form: { name: '', orig: '', promo: '', unit: '斤' },
    units: ['斤', '份', '把', '盒', '斤半'],
    unitIndex: 0,
    pickerNames: [],        // 商品目录候选
    showCount: 0,
    activeLadderTier: 0,    // 当前选中的梯级 (0: 自定义, 1: 18点8折, 2: 20点6折, 3: 21点保本甩卖)
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },

  onLoad: function () {
    this.applySkinClass(app.resolveSkin());
    this._load();
    this._loadCatalog();
  },

  onShow: function () {
    this.applySkinClass(app.resolveSkin());
    this._checkSandboxSync();
  },

  _load: function () {
    var saved = [];
    try { saved = wx.getStorageSync(STORE_KEY) || []; } catch (e) {}
    this.setData({ items: this._decorate(saved) });
  },

  _persist: function (items) {
    try {
      wx.setStorageSync(STORE_KEY, (items || []).map(function (it) {
        return {
          name: it.name,
          orig: it.orig,
          promo: it.promo,
          unit: it.unit,
          costPrice: it.costPrice || 0,
          breakevenPrice: it.breakevenPrice || 0,
          clearanceBreakeven: it.clearanceBreakeven || 0,
          ladderTier: it.ladderTier || 0,
          source: it.source || 'manual'
        };
      }));
    } catch (e) {}
  },

  _decorate: function (raw) {
    return (raw || []).filter(function (it) { return it && it.name && it.promo; }).map(function (it, idx) {
      var orig = parseFloat(it.orig) || 0;
      var promo = parseFloat(it.promo) || 0;
      var save = orig > promo ? Math.round((orig - promo) * 10) / 10 : 0;
      return {
        _key: 'promo-' + idx,
        name: String(it.name).slice(0, 12),
        orig: String(it.orig != null ? it.orig : ''),
        promo: typeof it.promo === 'number' ? it.promo.toFixed(1) : String(it.promo),
        unit: it.unit || '',
        origNum: orig,
        promoNum: promo,
        saveText: save > 0 ? (save % 1 === 0 ? String(save) : save.toFixed(1)) : '',
        costPrice: it.costPrice || 0,
        breakevenPrice: it.breakevenPrice || 0,
        clearanceBreakeven: it.clearanceBreakeven || 0,
        ladderTier: it.ladderTier || 0,
        source: it.source || 'manual'
      };
    });
  },

  _checkSandboxSync: function () {
    var syncKey = (storage.KEYS && storage.KEYS.SANDBOX_PROMO_SYNC) || 'qiantan_sandbox_promo_sync';
    var syncItem = null;
    try {
      syncItem = wx.getStorageSync(syncKey);
    } catch (e) {}
    if (!syncItem || !syncItem.name) return;

    try {
      wx.removeStorageSync(syncKey);
    } catch (e) {}

    var items = this.data.items.slice();
    var name = String(syncItem.name || '').trim().slice(0, 12);
    if (!name) return;
    var existingIdx = -1;
    for (var i = 0; i < items.length; i++) {
      if (items[i].name === name) {
        existingIdx = i;
        break;
      }
    }
    if (existingIdx >= 0) {
      items[existingIdx] = Object.assign({}, items[existingIdx], syncItem);
    } else {
      items.push(syncItem);
    }
    var decorated = this._decorate(items);
    this._persist(decorated);
    this.setData({ items: decorated });
    wx.showToast({ title: '已从决策沙盘导入测算条目', icon: 'success' });
  },

  _loadCatalog: function () {
    var self = this;
    // N8 分页生效后单页拉取会让超过 50 个 SKU 的商户后半部分商品永远选不到；
    // 与语音纠错 chips（voice.js）/ 供应商详情同款，走 app.fetchAllSkus 按页拉全量
    app.fetchAllSkus().then(function (list) {
      var names = (list || []).map(function (s) { return s && (s.name || s.sku_name); }).filter(Boolean);
      self.setData({ pickerNames: names });
    }).catch(function () { /* 静默：选择器是辅助入口，失败不阻塞表单 */ });
  },

  onField: function (e) {
    var f = e.currentTarget.dataset.field;
    var patch = {};
    patch['form.' + f] = e.detail.value;
    this.setData(patch);
  },

  onUnitChange: function () {
    var self = this;
    var units = this.data.units || [];
    var options = units.map(function (u, i) { return { label: u, value: String(i) }; });
    return ui.pickFrom({
      title: '计价单位',
      options: options,
      value: String(this.data.unitIndex || 0),
      searchable: false,
    }).then(function (r) {
      if (!r) return null;
      var idx = Number(r.value) || 0;
      if (idx < 0 || idx >= units.length) idx = 0;
      self.setData({ unitIndex: idx, 'form.unit': units[idx] || '斤' });
      return null;
    });
  },

  onPickSku: function () {
    var self = this;
    var names = this.data.pickerNames || [];
    if (!names.length) return Promise.resolve(null);
    var options = names.map(function (n) { return { label: n, value: n }; });
    return ui.pickFrom({
      title: '从商品目录带一条',
      options: options,
      value: this.data.form.name || '',
      searchable: true,
    }).then(function (r) {
      if (!r || !r.value) return null;
      self.setData({ 'form.name': r.value });
      return null;
    });
  },

  addItem: function () {
    var f = this.data.form;
    var name = (f.name || '').trim().slice(0, 12);
    var promoRaw = String(f.promo != null ? f.promo : '').trim();
    var origRaw = String(f.orig != null ? f.orig : '').trim();
    var promo = Number(promoRaw);
    var orig = origRaw === '' ? 0 : Number(origRaw);
    if (!name) { wx.showToast({ title: '写上品名', icon: 'none' }); return; }
    if (!promoRaw || !isFinite(promo) || promo <= 0 || promo > 100000) {
      wx.showToast({ title: '特价须在 0~100000 之间', icon: 'none' });
      return;
    }
    if (origRaw !== '' && (!isFinite(orig) || orig <= 0 || orig > 100000)) {
      wx.showToast({ title: '原价须为 0~100000 的有效数字', icon: 'none' });
      return;
    }
    var dup = this.data.items.some(function (it) { return it.name === name; });
    if (dup) { wx.showToast({ title: '「' + name + '」已在牌上，请先删除旧条目', icon: 'none' }); return; }
    if (orig > 0 && promo >= orig) { wx.showToast({ title: '特价应低于原价', icon: 'none' }); return; }
    var items = this.data.items.concat([{
      name: name,
      orig: orig > 0 ? String(Math.round(orig * 100) / 100) : '',
      promo: String(Math.round(promo * 100) / 100),
      unit: this.data.units[this.data.unitIndex],
      source: 'manual'
    }]);
    var decorated = this._decorate(items);
    this._persist(decorated);
    this.setData({
      items: decorated,
      form: { name: '', orig: '', promo: '', unit: this.data.units[this.data.unitIndex] }
    });
  },

  removeItem: function (e) {
    var idx = Number(e.currentTarget.dataset.index);
    var items = this.data.items.filter(function (_, i) { return i !== idx; });
    this._persist(items);
    this.setData({ items: items });
  },

  clearAll: function () {
    var self = this;
    if (!this.data.items.length) return;
    ui.danger({
      title: '清空特价牌',
      content: '今天的条目都会清掉，确定吗？',
      consequence: '今天已录入的特价条目将被全部清空且无法恢复，需要重新录入。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) return;
      self._persist([]);
      self.setData({ items: [], activeLadderTier: 0 });
    });
  },

  /** 一键应用临期折价阶梯 */
  applyLadderTier: function (e) {
    var tierId = Number(e.currentTarget.dataset.tier);
    var items = this.data.items || [];
    if (!items.length) {
      wx.showToast({ title: '特价牌暂无条目', icon: 'none' });
      return;
    }
    var updated = items.map(function (it) {
      return applyLadderToItem(it, tierId);
    });
    this._persist(updated);
    this.setData({
      items: updated,
      activeLadderTier: tierId
    });
    try { require('../../utils/haptic').medium(); } catch (err) {}
    wx.showToast({
      title: '已应用' + (tierId === 1 ? '18点8折' : tierId === 2 ? '20点6折' : '21点甩卖价'),
      icon: 'success'
    });
  },

  /** 导出高对比度叫卖小票/海报图片（离线 Canvas 2D 绘制） */
  exportPosterImage: function () {
    var self = this;
    if (!this.data.items.length) {
      wx.showToast({ title: '请先添加特价条目', icon: 'none' });
      return;
    }
    wx.showLoading({ title: '生成叫卖牌海报…' });

    var query = wx.createSelectorQuery();
    query.select('#posterCanvas')
      .fields({ node: true, size: true })
      .exec(function (res) {
        if (!res || !res[0] || !res[0].node) {
          wx.hideLoading();
          wx.showToast({ title: '截屏即可作为叫卖牌展示', icon: 'none' });
          return;
        }
        var canvas = res[0].node;
        var ctx = canvas.getContext('2d');
        var dpr = 2;
        try {
          var sys = wx.getSystemInfoSync();
          if (sys && sys.pixelRatio) dpr = sys.pixelRatio;
        } catch (e) {}

        var width = 750;
        var height = 1000;
        canvas.width = width * dpr;
        canvas.height = height * dpr;
        ctx.scale(dpr, dpr);

        // 1. 背景绘制：菜市深绿高对比
        ctx.fillStyle = '#0f3320';
        ctx.fillRect(0, 0, width, height);

        // 2. 头部招牌
        ctx.fillStyle = '#f4c86a';
        ctx.font = 'bold 52px PingFang SC, sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('今 日 特 价 · 叫 卖 牌', width / 2, 90);

        ctx.fillStyle = 'rgba(255, 255, 255, 0.7)';
        ctx.font = '24px sans-serif';
        ctx.fillText(
          ((app.globalData && app.globalData.merchantName) || '本摊位') + ' · 今日鲜货 先到先挑',
          width / 2,
          135
        );

        // 3. 循环绘制商品清单 (最多6条)
        var startY = 190;
        var rowH = 110;
        var totalCount = self.data.items.length;
        var truncated = totalCount > 6;
        var displayItems = self.data.items.slice(0, 6);
        displayItems.forEach(function (it, idx) {
          var y = startY + idx * rowH;
          ctx.fillStyle = 'rgba(255, 255, 255, 0.08)';
          ctx.fillRect(40, y, width - 80, 92);

          // 品名
          ctx.fillStyle = '#ffffff';
          ctx.font = 'bold 36px sans-serif';
          ctx.textAlign = 'left';
          ctx.fillText(it.name + (it.unit ? '/' + it.unit : ''), 65, y + 58);

          // 原价划线
          if (it.origNum > 0) {
            ctx.fillStyle = 'rgba(255, 255, 255, 0.45)';
            ctx.font = '26px sans-serif';
            ctx.fillText('¥' + it.orig, 360, y + 58);
          }

          // 特价特大字
          ctx.fillStyle = '#f4c86a';
          ctx.font = 'bold 48px Songti SC, serif';
          ctx.textAlign = 'right';
          ctx.fillText('¥' + it.promo, width - 70, y + 60);
        });

        // 4. 底部说明
        ctx.fillStyle = 'rgba(255, 255, 255, 0.5)';
        ctx.font = '22px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('扫摊位码立享特价 · 生鲜保鲜每日清盘', width / 2, height - 50);

        // 导出图片
        if (typeof wx.canvasToTempFilePath === 'function') {
          wx.canvasToTempFilePath({
            canvas: canvas,
            success: function (cRes) {
              wx.hideLoading();
              if (typeof wx.saveImageToPhotosAlbum === 'function') {
                wx.saveImageToPhotosAlbum({
                  filePath: cRes.tempFilePath,
                  success: function () {
                    haptic.success();
                    if (truncated) {
                      wx.showToast({ title: '海报已存相册（版面限前 6 条，共 ' + totalCount + ' 条）', icon: 'none', duration: 2800 });
                    } else {
                      wx.showToast({ title: '叫卖海报已存入相册', icon: 'success' });
                    }
                  },
                  fail: function () {
                    wx.showToast({
                      title: truncated ? '已生成预览（仅含前 6 条，共 ' + totalCount + ' 条），可长按保存' : '已开启大图预览，可长按保存',
                      icon: 'none',
                      duration: truncated ? 2800 : 2000
                    });
                    if (typeof wx.previewImage === 'function') {
                      wx.previewImage({ urls: [cRes.tempFilePath] });
                    }
                  }
                });
              } else if (typeof wx.previewImage === 'function') {
                wx.showToast({
                  title: truncated ? '已生成预览（仅含前 6 条，共 ' + totalCount + ' 条），可长按保存' : '已开启大图预览，可长按保存',
                  icon: 'none',
                  duration: truncated ? 2800 : 2000
                });
                wx.previewImage({ urls: [cRes.tempFilePath] });
              }
            },
            fail: function () {
              wx.hideLoading();
              wx.showToast({ title: '生成图片失败', icon: 'none' });
            }
          });
        } else {
          wx.hideLoading();
          if (truncated) {
            wx.showToast({ title: '海报仅展示前 6 条（共 ' + totalCount + ' 条）', icon: 'none', duration: 2800 });
          } else {
            wx.showToast({ title: '海报生成完成', icon: 'success' });
          }
        }
      });
  },

  enterShow: function () {
    if (!this.data.items.length) { wx.showToast({ title: '先加一条特价', icon: 'none' }); return; }
    this.setData({ mode: 'show', showCount: this.data.items.length });
    if (typeof wx.setNavigationBarColor === 'function') {
      wx.setNavigationBarColor({ frontColor: '#ffffff', backgroundColor: '#14502e' });
    }
  },

  exitShow: function () {
    this.setData({ mode: 'edit' });
    if (typeof wx.setNavigationBarColor === 'function') {
      var dark = !!this.data.uiDark;
      wx.setNavigationBarColor({
        frontColor: dark ? '#ffffff' : '#000000',
        backgroundColor: dark ? '#121812' : '#ffffff'
      });
    }
  },
});
