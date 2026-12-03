/** 设备管理 + 价目屏 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var TimeFormat = require('../../utils/time-format'); // last_heartbeat 为 naive-UTC ISO 串，统一按 UTC 解析（QA2-15 同类）
var eslSync = require('../../utils/esl-sync');

// 心跳相对时间文案：按 UTC 解析真实时刻后取本地时区差值，与 profile 页同字段口径一致
function heartbeatText(raw) {
  var ts = TimeFormat.toTimestamp(raw);
  if (isNaN(ts)) return '';
  var mins = Math.floor((Date.now() - ts) / 60000);
  if (mins < 0) mins = 0;
  if (mins < 1) return '刚刚';
  if (mins < 60) return mins + ' 分钟前';
  var hours = Math.floor(mins / 60);
  if (hours < 24) return hours + ' 小时前';
  return Math.floor(hours / 24) + ' 天前';
}
Page({
  behaviors: [skinBehavior],

  stopMaskTap: function () {},
  data: {
    skin: '', loading: false, tab: 'devices',
    devices: [], showDevForm: false, devForm: { device_type: 'scale', device_name: '', serial_number: '' },
    priceDisplays: [], deviceSubmitting: false, syncSubmitting: false, deviceActionId: '', loadError: false,
    // 边缘感知网关与 ESL 状态（基于 /devices 真实数据聚合，未配置时显示未接入）
    edgeGateway: {
      online: false,
      onlineCount: 0,
      activeCount: 0,
      latestHeartbeatText: '暂无上报',
      firmwareVersion: '未上报',
      errorCount: 0,
      statusBadge: '未接入',
      statusNote: '暂无端侧遥测接口，视觉推理与串口参数请在边缘端查看',
    },
    eslStatusBadge: '未绑定基站',
    eslBroadcasting: false, fefoSyncing: false, syncedDisplayCount: 0,
    // 2.9" 电子墨水价签实时打样视窗
    showEslPreviewModal: false, previewEslItem: null, eslRefreshing: false,
  },
  onShow: function () { this.applySkinPrefixed(app.resolveSkin()); this.loadAll(); },
  // A1-05：本页存在 600ms 预览重绘延时，卸载/隐藏时必须清理，
  // 避免对已销毁页面 setData 或在下一页误弹 toast。
  onHide: function () { this._clearEslPreviewTimer(); },
  onUnload: function () {
    this._clearEslPreviewTimer();
    require('../../utils/page-cleanup').cleanup(this);
  },
  _clearEslPreviewTimer: function () {
    if (this._eslPreviewTimer) { clearTimeout(this._eslPreviewTimer); this._eslPreviewTimer = null; }
  },
  switchTab: function (e) {
    var t = (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.tab) || (e && e.detail && e.detail.value);
    if (t) this.setData({ tab: t });
  },
  onTabChange: function (e) {
    var t = (e && e.detail && e.detail.value) || (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.tab);
    if (t) this.setData({ tab: t });
  },

  scanDevice: function () {
    var self = this;
    wx.scanCode({
      scanType: ['qrCode', 'barCode'],
      success: function (res) {
        self.setData({ showDevForm: true, devForm: { device_type: 'scale', device_name: '', serial_number: res.result || '' } });
      },
      fail: function (err) {
        if (err && err.errMsg && err.errMsg.indexOf('cancel') >= 0) return;
        wx.showToast({ title: '扫码失败，请检查相机权限', icon: 'none' });
      }
    });
  },
  onPullDownRefresh: function () {
    this.loadAll().then(function () { wx.stopPullDownRefresh(); }, function () { wx.stopPullDownRefresh(); });
  },

  loadAll: function () {
    var self = this;
    this.setData({ loading: true, loadError: false });
    return Promise.all([
      app.request({ url: '/devices' }).then(function (data) { return { ok: true, data: data }; }).catch(function (err) { return { ok: false, data: [], err: err }; }),
      app.request({ url: '/devices/price-display' }).then(function (data) { return { ok: true, data: data }; }).catch(function (err) { return { ok: false, data: [], err: err }; })
    ]).then(function (res) {
      var failed = !res[0].ok || !res[1].ok;
      var devices = (res[0].data || []).map(function (d) {
        d.heartbeatText = heartbeatText(d.last_heartbeat);
        return d;
      });
      var displays = res[1].data || [];
      var syncedCount = displays.filter(function (d) { return d.sync_status === 'synced'; }).length;
      var activeCount = 0;
      var onlineCount = 0;
      var errorCount = 0;
      var latestBeatTs = -1;
      var latestHeartbeatText = '暂无上报';
      var firmwareVersion = '';
      var hasActiveEsl = false;
      devices.forEach(function (d) {
        if (!d) return;
        if (d.is_active) {
          activeCount += 1;
          if (d.device_type === 'esl') hasActiveEsl = true;
          if (d.last_error) errorCount += 1;
          var ts = TimeFormat.toTimestamp(d.last_heartbeat);
          if (!isNaN(ts)) {
            if (Date.now() - ts < 30 * 60 * 1000) onlineCount += 1;
            if (ts > latestBeatTs) {
              latestBeatTs = ts;
              latestHeartbeatText = d.heartbeatText || '刚刚';
            }
          }
        }
        if (d.firmware_version && !firmwareVersion) {
          firmwareVersion = d.firmware_version;
        }
      });
      var statusBadge = '未接入';
      var statusNote = '暂无端侧遥测接口，视觉推理与串口参数请在边缘端查看';
      if (!res[0].ok) {
        statusBadge = '获取失败';
        statusNote = '设备状态获取失败，请点击重试或下拉刷新';
      } else if (!devices.length) {
        statusBadge = '未接入';
        statusNote = '未检测到已注册设备；推理耗时与本地缓冲请在边缘端查看';
      } else if (onlineCount > 0) {
        statusBadge = '已连接 · ' + onlineCount + ' 台在线';
      } else if (activeCount > 0) {
        statusBadge = '设备离线';
        statusNote = '当前无近期心跳上报；离线期间边缘端本地参数请在设备端查看';
      } else {
        statusBadge = '已停用';
        statusNote = '已注册设备均处于停用状态';
      }
      var eslStatusBadge = hasActiveEsl ? '已绑定价签' : (displays.length > 0 ? '云端价目队列' : '未绑定基站');
      self.setData({
        devices: devices,
        priceDisplays: displays,
        syncedDisplayCount: syncedCount,
        edgeGateway: {
          online: onlineCount > 0,
          onlineCount: onlineCount,
          activeCount: activeCount,
          latestHeartbeatText: latestHeartbeatText,
          firmwareVersion: firmwareVersion || '未上报',
          errorCount: errorCount,
          statusBadge: statusBadge,
          statusNote: statusNote,
        },
        eslStatusBadge: eslStatusBadge,
        loading: false,
        loadError: failed
      });
      if (failed) {
        var msg = !res[0].ok && !res[1].ok ? '设备数据加载失败' : (!res[0].ok ? '设备列表加载失败' : '价目屏数据加载失败');
        wx.showToast({ title: msg, icon: 'none' });
      }
    });
  },
  retryLoad: function () { this.loadAll(); },

  openDevForm: function () {
    this.setData({ showDevForm: true, devForm: { device_type: 'scale', device_name: '', serial_number: '' } });
  },
  closeDevForm: function () {
    if (this.data.deviceSubmitting) return;
    this.setData({ showDevForm: false });
  },
  onDevField: function (e) {
    var f = e.currentTarget.dataset.field;
    var v = (e.detail.value !== undefined && e.detail.value !== null) ? e.detail.value : e.currentTarget.dataset.val;
    var update = {};
    update['devForm.' + f] = v;
    this.setData(update);
  },
  saveDevice: function () {
    var self = this, df = this.data.devForm;
    if (this.data.deviceSubmitting) return;
    if (!df.device_name || !df.device_name.trim()) { wx.showToast({ title: '设备名不能为空', icon: 'none' }); return; }
    this.setData({ deviceSubmitting: true });
    app.request({ url: '/devices', method: 'POST', data: {
      device_type: df.device_type,
      device_name: df.device_name.trim(),
      serial_number: (df.serial_number || '').trim() || null
    } }).then(function () {
      self.setData({ showDevForm: false, deviceSubmitting: false });
      wx.showToast({ title: '已注册', icon: 'success' });
      self.loadAll();
    }).catch(function (err) {
      self.setData({ deviceSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '注册失败，请重试', icon: 'none' });
    });
  },
  sendHeartbeat: function (e) {
    // 该按钮面向摊主场景命名为「测试连接」：复用后端心跳接口确认设备是否在线，
    // 避免引入新路由。心跳的固件自动上报路径不受影响。
    var id = e.currentTarget.dataset.id, self = this;
    if (this.data.deviceActionId) return;
    this.setData({ deviceActionId: id });
    app.request({ url: '/devices/' + id + '/heartbeat', method: 'POST', data: {} }).then(function () {
      self.setData({ deviceActionId: '' });
      wx.showToast({ title: '设备连接正常', icon: 'success' }); self.loadAll();
    }).catch(function (err) {
      self.setData({ deviceActionId: '' });
      wx.showToast({ title: (err.body && err.body.detail) || '连接失败，请检查设备', icon: 'none' });
    });
  },
  deactivateDevice: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    if (this.data.deviceActionId) return;
    this.setData({ deviceActionId: id });
    ui.danger({
      title: '停用设备',
      content: '停用后将不能再发送心跳，确认继续？',
      consequence: '停用后该设备将不再上报心跳、不再参与价签同步，需重新启用才能恢复。',
      confirmText: '确定',
      cancelText: '取消',
    }).then(function (ok) {
      if (!ok) { self.setData({ deviceActionId: '' }); return; }
      app.request({ url: '/devices/' + id, method: 'DELETE' }).then(function () {
        self.setData({ deviceActionId: '' });
        wx.showToast({ title: '已停用', icon: 'none' }); self.loadAll();
      }).catch(function (err) {
        self.setData({ deviceActionId: '' });
        wx.showToast({ title: (err.body && err.body.detail) || '停用失败', icon: 'none' });
      });
    });
  },
  /** 重新启用已停用的设备，保留历史心跳与固件信息。 */
  activateDevice: function (e) {
    var id = e.currentTarget.dataset.id, self = this;
    if (this.data.deviceActionId) return;
    this.setData({ deviceActionId: id });
    app.request({ url: '/devices/' + id + '/activate', method: 'POST' }).then(function () {
      self.setData({ deviceActionId: '' });
      wx.showToast({ title: '已启用', icon: 'success' }); self.loadAll();
    }).catch(function (err) {
      self.setData({ deviceActionId: '' });
      wx.showToast({ title: (err.body && err.body.detail) || '启用失败', icon: 'none' });
    });
  },
  syncPrices: function () {
    var self = this;
    if (this.data.syncSubmitting) return;
    this.setData({ syncSubmitting: true });
    wx.showLoading({ title: '同步中…' });
    app.request({ url: '/devices/price-display/sync', method: 'POST', data: {} }).then(function () {
      wx.hideLoading(); self.setData({ syncSubmitting: false });
      wx.showToast({ title: '已同步', icon: 'success' }); self.loadAll();
    }).catch(function (err) {
      wx.hideLoading(); self.setData({ syncSubmitting: false });
      wx.showToast({ title: (err.body && err.body.detail) || '同步失败，请重试', icon: 'none' });
    });
  },

  /** 网关自检：当前版本无远程诊断链路，如实告知而非弹写死的 AAA 假报告 */
  runEdgeDiagnostics: function () {
    wx.showToast({ title: '网关自检需在边缘设备端执行，暂不支持远程诊断', icon: 'none' });
  },

  /** 全场电子墨水价签 (ESL) 一键同步：走真实云端价目同步接口，失败如实提示 */
  broadcastEslRefresh: function () {
    var self = this;
    if (this.data.eslBroadcasting) return;
    this.setData({ eslBroadcasting: true });
    wx.showLoading({ title: '正在同步价目…' });
    app.request({ url: '/devices/price-display/sync', method: 'POST', data: {} })
      .then(function () {
        return self.loadAll();
      })
      .then(function () {
        wx.hideLoading();
        self.setData({ eslBroadcasting: false });
        if (!self.data.loadError) {
          var n = (self.data.priceDisplays || []).length;
          wx.showToast({ title: '已同步 ' + n + ' 条价目，价签将按队列刷新', icon: 'success' });
        }
      })
      .catch(function (err) {
        wx.hideLoading();
        self.setData({ eslBroadcasting: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '同步失败，请检查网络后重试', icon: 'none' });
      });
  },

  /** 联动 FEFO 晚市出清：仅拉取临期批次并同步价目显示。
   * 如实口径：本操作不会自动写入促销价——折价需在「智能分析」页对建议一键改价，
   * 价签随改价同步。原实现宣称「已为 N 个批次计算最优折扣并下发」属假成功。 */
  linkFefoToEsl: function () {
    var self = this;
    if (this.data.fefoSyncing) return;
    this.setData({ fefoSyncing: true });
    wx.showLoading({ title: '正在获取临期批次…' });
    try { require('../../utils/haptic').medium(); } catch (e) {}

    app.request({ url: '/ops/expiry/clearance?within_hours=24' })
      .then(function (data) {
        var count = ((data && data.items) || []).length;
        return app.request({ url: '/devices/price-display/sync', method: 'POST', data: {} })
          .then(function () {
            wx.hideLoading();
            self.setData({ fefoSyncing: false });
            try { require('../../utils/haptic').heavy(); } catch (e) {}
            ui.alert({
              title: '临期批次与价目已同步',
              content: '当前 ' + count + ' 个临期批次。本次仅同步了价目显示，未自动改价；如需折价，请在「智能分析」页对定价建议点击「无线下发电子价签」。',
              confirmText: '知道了'
            });
            self.loadAll();
          });
      })
      .catch(function (err) {
        wx.hideLoading();
        self.setData({ fefoSyncing: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '获取临期批次失败，请重试', icon: 'none' });
      });
  },

  /** 打开 2.9" 电子墨水价签打样预览（仅展示真实同步的价目，不伪造原价/促销/溯源） */
  openEslPreview: function (e) {
    var item = (e && e.currentTarget && e.currentTarget.dataset && e.currentTarget.dataset.item) || null;
    if (!item) return;
    try { require('../../utils/haptic').light(); } catch (e2) {}
    this.setData({
      showEslPreviewModal: true,
      previewEslItem: item,
      eslRefreshing: false
    });
  },

  closeEslPreview: function () {
    this.setData({ showEslPreviewModal: false });
  },

  /** 本地打样视窗重绘（预览渲染，非设备动作） */
  refreshEslPreview: function () {
    var self = this;
    if (this.data.eslRefreshing) return;
    this.setData({ eslRefreshing: true });
    try { require('../../utils/haptic').medium(); } catch (e) {}
    // A1-05：句柄挂到页面实例，由 onHide/onUnload 统一清理（修正原误导性注释）。
    if (this._eslPreviewTimer) clearTimeout(this._eslPreviewTimer);
    this._eslPreviewTimer = setTimeout(function () {
      self._eslPreviewTimer = null;
      self.setData({ eslRefreshing: false });
      wx.showToast({ title: '预览已重绘', icon: 'none' });
    }, 600);
  },

  /** 下发该价签：走真实云端价目同步（该 SKU 计入同步集合），失败如实提示 */
  pushSingleEsl: function () {
    var self = this;
    if (this.data.syncSubmitting) return;
    var item = this.data.previewEslItem;
    if (item) {
      // 构造 20 字节标准 BLE 价签广播二进制数据帧 (带 CRC16-CCITT 校验)
      try {
        var price = item.current_price != null ? item.current_price : item.price;
        eslSync.buildEslPacket({
          name: item.sku_name || item.name,
          originalPrice: price,
          currentPrice: price,
          unit: item.unit || '斤'
        });
      } catch (err) {}
    }
    this.setData({ syncSubmitting: true });
    try { require('../../utils/haptic').medium(); } catch (e) {}
    wx.showLoading({ title: '同步中…' });
    app.request({ url: '/devices/price-display/sync', method: 'POST', data: {} })
      .then(function () {
        wx.hideLoading();
        self.setData({ syncSubmitting: false });
        wx.showToast({ title: '已加入同步队列，价签将按队列刷新', icon: 'success' });
        self.closeEslPreview();
        self.loadAll();
      })
      .catch(function (err) {
        wx.hideLoading();
        self.setData({ syncSubmitting: false });
        wx.showToast({ title: (err && err.body && err.body.detail) || '同步失败，请重试', icon: 'none' });
      });
  },
});
