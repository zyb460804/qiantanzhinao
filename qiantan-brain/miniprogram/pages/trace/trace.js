/** 食品安全追溯 — 消费者扫码查看 + 摊主批次管理
 *
 *  双模式：
 *    - 有 traceCode（扫码进入）→ 消费者追溯视图
 *    - 无 traceCode（导航进入）→ 摊主批次管理视图
 */
var app = getApp();
var ui = require('../../utils/ui');
var skinBehavior = require('../../utils/skin-behavior');
var PermissionGate = require('../../utils/permission-gate');
var TimeFormat = require('../../utils/time-format');
var qrQuery = require('../../utils/qr-query');

var STATUS_LABELS = {
  sellable: '可售', near_expiry: '临期', locked: '已锁定',
  sold_out: '售罄', wasted: '已报损', returned: '已退货',
  recalled: '已召回', destroyed: '已销毁', removed: '已下架'
};
var STATUS_COLORS = {
  sellable: 'green', near_expiry: 'amber', locked: 'red',
  sold_out: 'muted', wasted: 'muted', returned: 'muted',
  recalled: 'red', destroyed: 'red', removed: 'red'
};

Page({
  behaviors: [skinBehavior],

  toggleTraceDetail: function (e) {
    var k = e.currentTarget.dataset.fold;
    var patch = {};
    patch[k] = !this.data[k];
    this.setData(patch);
  },

  stopMaskTap: function () {},

  data: {
    skinClass: '',
    mode: 'consumer',  // consumer | owner
    traceCode: '', loading: true, error: null, trace: null,

    // 消费者查询时间与互动
    liveVerifyTime: '',
    // v5 折叠（2026-10-24）：扫码首屏只留判定+快检指标，全链时间轴/批次档案默认收起
    traceExpanded: false, archiveExpanded: false,
    antiFakeCode: '',
    liked: false,
    // 修复（MOD-97）：likeCount 168 写死假数据已移除——系统无跨消费者点赞
    // 后端，不展示虚构计数；点赞仅本机 storage 记录
    showTrustModal: false,
    timelineNodes: [],

    // 批次管理
    batches: [], batchesLoading: true, batchesError: false,
    expandedBatchId: '',
    checklist: null, checklistLoading: false,

    // 二维码弹窗
    showQR: false, qrCode: '', qrBatchLabel: '', qrImageUrl: '',

    // 食品安全信息公示立牌
    showStandBoard: false,
    stallName: '',
  },

  onLoad: function (options) {
    this.applySkinClass(app.resolveSkin());
    var code = options.code || options.scene || '';
    if (code && code.indexOf('%') >= 0) {
      try { code = decodeURIComponent(code); } catch (e) {}
    }
    if (!code && options.q) {
      // 扫普通链接二维码：q 是整条 URL 的编码串，须先解码再取 ? 后子串解析
      // （两页共用 utils/qr-query，同 pkg-customer/pages/menu/menu.js 口径）
      code = qrQuery.parseScanQuery(options.q).code || '';
    }
    if (code) {
      this.setData({ mode: 'consumer', traceCode: code });
      try {
        var likes = wx.getStorageSync('qt_trace_likes') || {};
        this.setData({ liked: !!likes[code] });
      } catch (e) {}
      this.loadConsumerTrace(code);
    } else {
      this.setData({ mode: 'owner' });
    }
  },

  onUnload: function () {
    require('../../utils/page-cleanup').cleanup(this);
  },

  onShow: function () {
    // 消费者扫码模式不鉴权；摊主批次管理模式后端 GET /food-safety/batches 仅要求
    // 商户登录——门禁从 batch_lock/batch_destroy（仅 owner/market_admin，manager
    // 连只读批次列表也进不来）放宽为不再前置拦截（MOD-13③）：未登录请求由
    // 401 错误面兜底，锁定/召回/销毁/录入快检等敏感操作由后端对应
    // require_permission 兜底 403。PermissionGate 保留给未来按钮级显隐使用。
    this.applySkinClass(app.resolveSkin());
    this.setData({ stallName: (app.globalData && app.globalData.merchantName) || '本摊位' });
    if (this.data.mode === 'owner' && this.data.batches.length === 0) {
      this.loadBatches();
      this.loadChecklist();
    }
  },

  onPullDownRefresh: function () {
    var self = this;
    if (this.data.mode === 'owner') {
      this.loadBatches(function () { wx.stopPullDownRefresh(); });
      this.loadChecklist();
    } else {
      this.loadConsumerTrace(this.data.traceCode, function () { wx.stopPullDownRefresh(); });
    }
  },

  // ── 消费者模式 ──────────────────────────────────

  /** 记录本次查询时刻（只写一次）。此前是每秒刷新的「动态防伪核验」时钟，
   *  会让消费者误以为页面在实时核验，实际数据只来自一次查询。 */
  _markQueryTime: function () {
    var d = new Date();
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    this.setData({ liveVerifyTime: d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
      pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()) });
  },

  loadConsumerTrace: function (code, callback) {
    var self = this;
    var seq = (this._traceSeq = (this._traceSeq || 0) + 1);
    this._markQueryTime();
    this.setData({ loading: true, error: null });
    app.request({
      url: '/food-safety/trace/' + encodeURIComponent(code),
      method: 'GET', auth: false
    }).then(function (data) {
      if (seq !== self._traceSeq) { if (callback) callback(); return; }
      var trace = (data && data.trace) ? data.trace : data;
      var status = trace && trace.status;
      var sl = STATUS_LABELS[status] || status || '未知';
      var sc = STATUS_COLORS[status] || 'muted';
      // 诚实口径：判定结论只基于后端真实快检记录（has_inspection_record + inspection_result），
      // 无记录的批次不再宣示「农残快检合格 · 定性阴性」
      var hasInspection = !!(trace && (trace.has_inspection_record || trace.inspection_result));
      var inspectPass = hasInspection && trace.inspection_result === 'pass';
      var isSafe = !!(trace && trace.is_recalled ? false : (hasInspection ? inspectPass : (status === 'sellable' || status === 'near_expiry')));
      var certs = trace && trace.certificates;
      var certList = [];
      if (certs) {
        if (typeof certs === 'string') { try { certs = JSON.parse(certs); } catch (e) {} }
        if (Array.isArray(certs)) certList = certs.map(function (c) { return typeof c === 'string' ? { name: c } : c; });
        else if (certs && typeof certs === 'object') certList = Object.keys(certs).map(function (k) { return { name: k, value: certs[k] }; });
      }

      // 时间轴只由真实数据构成：某环节无记录就不渲染该站，绝不编造
      // 「05:20 入场/06:15 质检」等硬编码四站与阴性结论
      var timelineNodes = [];
      var stepNo = 0;
      var pushNode = function (title, time, tag, desc) {
        stepNo += 1;
        timelineNodes.push({ step: stepNo, title: title, time: time, tag: tag, desc: desc });
      };
      if (trace && (trace.origin || trace.supplier_name)) {
        pushNode('源头信息 · 供应商档案', trace.purchase_date || '', '源头登记',
          (trace.origin || '') + (trace.supplier_name ? ' 供应商：' + trace.supplier_name : '') || '批次登记的产地与供应商信息。');
      }
      if (trace && trace.cold_chain_temp) {
        pushNode('冷链温控记录', '', '温控登记',
          '登记冷链温度：' + trace.cold_chain_temp + '。');
      }
      if (hasInspection) {
        pushNode('快检记录 · 农残', '', inspectPass ? '登记合格' : '登记不合格',
          (trace.test_standard || '') + (trace.inhibition_rate ? '，农药残留抑制率 ' + trace.inhibition_rate : '') +
          '。结论：' + (inspectPass ? '合格' : '不合格'));
      }
      if (trace && (trace.market_name || self.data.stallName)) {
        pushNode('在售摊位信息', '', '摊主登记',
          (trace.market_name ? trace.market_name + ' ' : '') + '摊位：' + (self.data.stallName || '本摊位'));
      }

      self.setData({
        loading: false, trace: trace, error: null,
        statusLabel: sl, statusColor: sc, isSafe: isSafe,
        hasInspection: hasInspection, inspectPass: inspectPass,
        bannerIcon: isSafe ? '✓' : '！',
        certList: certList, hasCerts: certList.length > 0,
        antiFakeCode: trace && trace.trace_code ? trace.trace_code : '',
        timelineNodes: timelineNodes
      });
      if (callback) callback();
    }).catch(function (err) {
      if (seq !== self._traceSeq) { if (callback) callback(); return; }
      self.setData({
        loading: false,
        error: (err && err.body && err.body.detail) || (err && err.message) || '未找到追溯信息'
      });
      if (callback) callback();
    });
  },

  toggleLike: function () {
    var nextLiked = !this.data.liked;
    // 修复（MOD-97）：点赞状态按追溯码持久化到本机 storage，不再刷新即重置；
    // 无跨消费者共享后端，文案如实说明
    try {
      var key = 'qt_trace_likes';
      var likes = wx.getStorageSync(key) || {};
      // BUG-027：限制本地点赞记录条数，避免长期累积撑爆 storage 单键上限
      var MAX_LIKES = 200;
      var codes = Object.keys(likes);
      if (nextLiked && codes.length >= MAX_LIKES) delete likes[codes[0]];
      if (nextLiked) likes[this.data.traceCode] = true;
      else delete likes[this.data.traceCode];
      wx.setStorageSync(key, likes);
    } catch (e) {}
    this.setData({ liked: nextLiked });
    wx.showToast({
      title: nextLiked ? '已记录在本机 · 为诚信商户加油' : '已取消点赞',
      icon: 'none'
    });
  },

  openTrustModal: function () {
    this.setData({ showTrustModal: true });
  },

  closeTrustModal: function () {
    this.setData({ showTrustModal: false });
  },

  copyCode: function () {
    wx.setClipboardData({ data: this.data.traceCode, success: function () { wx.showToast({ title: '已复制', icon: 'success' }); } });
  },

  retryQuery: function (e) {
    var code = e && e.currentTarget ? e.currentTarget.dataset.code : this.data.traceCode;
    if (code) this.loadConsumerTrace(code);
  },

  reportIssue: function () {
    var self = this;
    ui.prompt({
      title: '反馈问题', placeholder: '描述商品或溯源信息的问题...', value: '',
    }).then(function (text) {
      if (text && text.trim()) {
        // 消费者扫码场景无商户 token，原 /feedback 会被 ensureLogin 卡住。
        // 改用 /food-safety/trace/{code}/feedback 公开通道，由后端反查批次归属商户。
        app.request({
          url: '/food-safety/trace/' + encodeURIComponent(self.data.traceCode) + '/feedback',
          method: 'POST', auth: false,
          data: { content: text.trim(), page: 'pages/trace/trace' }
        }).then(function () { wx.showToast({ title: '感谢反馈！', icon: 'success' }); })
          .catch(function () { wx.showToast({ title: '反馈未送达：请检查网络后重新提交，或稍后再试', icon: 'none' }); });
      }
    });
  },

  // ── 摊主模式 ──────────────────────────────────

  loadBatches: function (callback) {
    // 重试按钮 bindtap 直接绑定本函数时，event 会被当作 callback 传入，需过滤
    if (typeof callback !== 'function') callback = null;
    var self = this;
    this.setData({ batchesLoading: true });
    app.request({ url: '/food-safety/batches?limit=30' })
      .then(function (data) {
        var batches = Array.isArray(data) ? data : [];
        self.setData({ batches: batches, batchesLoading: false, batchesError: false });
        if (callback) callback();
      })
      .catch(function () {
        self.setData({ batchesLoading: false, batchesError: true });
        if (callback) callback();
      });
  },

  loadChecklist: function () {
    var self = this;
    this.setData({ checklistLoading: true });
    app.request({ url: '/food-safety/daily-checklist' })
      .then(function (data) { self.setData({ checklist: data, checklistLoading: false }); })
      .catch(function () { self.setData({ checklistLoading: false }); });
  },

  toggleExpand: function (e) {
    var id = e.currentTarget.dataset.id;
    this.setData({ expandedBatchId: this.data.expandedBatchId === id ? '' : id });
  },

  generateQR: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    wx.showLoading({ title: '生成中...' });
    app.request({ url: '/food-safety/batches/' + batchId + '/generate-qr', method: 'POST', data: {} })
      .then(function (res) {
        wx.hideLoading();
        var code = res && res.trace_code;
        // 后端响应 data 顶层为 batch_id/trace_code/qr_payload，batch_label 在 qr_payload 内。
        var payload = (res && res.qr_payload) || {};
        if (code) {
          // 后端二维码图片地址
          var qrImgUrl = app.globalData.apiBase + '/food-safety/trace/' + encodeURIComponent(code) + '/qr-image';
          self.setData({
            showQR: true,
            qrCode: code,
            qrBatchLabel: payload.batch_label || '',
            qrImageUrl: qrImgUrl
          });
        }
        self.loadBatches();
      })
      .catch(function (err) {
        wx.hideLoading();
        wx.showToast({ title: (err && err.body && err.body.detail) || '生成失败', icon: 'none' });
      });
  },

  /** 关闭二维码弹窗 */
  closeQR: function () {
    this.setData({ showQR: false });
  },

  /** 保存二维码图片到相册 */
  saveQR: function () {
    var self = this;
    if (!self.data.qrImageUrl) {
      wx.showToast({ title: '暂无二维码图片', icon: 'none' });
      return;
    }
    wx.showLoading({ title: '保存中...', mask: true });
    var loadingCleared = false;
    function safeHide() {
      if (!loadingCleared) {
        loadingCleared = true;
        wx.hideLoading();
      }
    }
    wx.downloadFile({
      url: self.data.qrImageUrl,
      success: function (res) {
        if (!res || (res.statusCode && res.statusCode !== 200) || !res.tempFilePath) {
          safeHide();
          wx.showToast({ title: '获取图片文件失败', icon: 'none' });
          return;
        }
        wx.saveImageToPhotosAlbum({
          filePath: res.tempFilePath,
          success: function () {
            safeHide();
            wx.showToast({ title: '已保存到相册', icon: 'success' });
          },
          fail: function () {
            safeHide();
            ui.confirm({
              title: '需要授权', content: '请允许保存图片到相册，用于打印二维码标签。',
            }).then(function (ok) {
              if (ok) wx.openSetting();
            });
          }
        });
      },
      fail: function (err) {
        safeHide();
        wx.showToast({ title: '下载失败，请检查网络后重试', icon: 'none' });
      },
      complete: function (res) {
        if (!res || res.statusCode !== 200) {
          safeHide();
        }
      }
    });
  },

  /** 复制追溯码 */
  copyQRCode: function () {
    wx.setClipboardData({ data: this.data.qrCode, success: function () { wx.showToast({ title: '追溯码已复制', icon: 'success' }); } });
  },

  /** 锁定批次 */
  lockBatch: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    // 防重复提交：锁定是写操作，确认回调连点会重复 POST（同 _batchBusy 实例锁）
    if (this._batchBusy) return;
    ui.danger({
      title: '确认锁定', content: '锁定后 POS 将立即停止销售此批次。',
      consequence: '该批次会立即停售，收银台无法再扫码售出，需手动解锁后才能恢复。',
      confirmText: '确定', cancelText: '取消',
    }).then(function (ok) {
      if (!ok || self._batchBusy) return;
      self._batchBusy = true;
      app.request({ url: '/food-safety/batches/' + batchId + '/lock', method: 'POST', data: { reason: '食品安全检查' } })
        .then(function () { self._batchBusy = false; wx.showToast({ title: '已锁定', icon: 'success' }); self.loadBatches(); })
        .catch(function (err) { self._batchBusy = false; wx.showToast({ title: (err && err.body && err.body.detail) || '锁定失败：批次状态可能已变化，请下拉刷新批次列表后重试', icon: 'none' }); });
    });
  },

  /** 解锁批次 */
  unlockBatch: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    // 与 lockBatch 对称补二次确认：解锁后收银台立即恢复销售该批次，
    // 误触会把本该停售的批次放回货架
    if (this._batchBusy) return;
    ui.confirm({
      title: '确认解锁', content: '解锁后该批次将立即恢复销售，确认吗？',
    }).then(function (ok) {
      if (!ok || self._batchBusy) return;
      self._batchBusy = true;
      app.request({ url: '/food-safety/batches/' + batchId + '/unlock', method: 'POST', data: {} })
        .then(function () { self._batchBusy = false; wx.showToast({ title: '已解锁', icon: 'success' }); self.loadBatches(); })
        .catch(function (err) { self._batchBusy = false; wx.showToast({ title: (err && err.body && err.body.detail) || '解锁失败：请检查网络，或下拉刷新批次列表后重试', icon: 'none' }); });
    });
  },

  /** 录入快检结果（pass/fail） */
  inspectBatch: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    if (this._batchBusy) return;
    ui.choose({
      title: '录入快检结果',
      items: [
        { label: '✓ 合格', value: 'pass' },
        { label: '✗ 不合格', value: 'fail', danger: true },
      ],
    }).then(function (r) {
      if (!r) return;
      // tapIndex 0 → pass, 1 → fail
      var result = r.index === 0 ? 'pass' : (r.index === 1 ? 'fail' : null);
      if (!result || self._batchBusy) return;
      self._batchBusy = true;
      app.request({
        url: '/food-safety/batches/' + batchId + '/inspect', method: 'POST',
        data: { result: result }
      }).then(function () {
        self._batchBusy = false;
        wx.showToast({ title: '快检已记录', icon: 'success' });
        self.loadBatches();
        self.loadChecklist();
      }).catch(function (err) {
        self._batchBusy = false;
        wx.showToast({ title: (err && err.body && err.body.detail) || '快检结果未保存：请检查网络后重新录入，或下拉刷新批次', icon: 'none' });
      });
    });
  },

  /** 召回批次 */
  recallBatch: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    if (this._batchBusy) return;
    ui.prompt({
      title: '确认召回',
      content: '召回为不可逆的食品安全操作，该批次将立即下架停售。',
      placeholder: '请输入召回原因（如：监管部门通知）',
      value: '',
    }).then(function (reason) {
      if (reason === null || self._batchBusy) return;
      self._batchBusy = true;
      reason = (reason || '').trim() || '食品安全召回';
      app.request({
        url: '/food-safety/batches/' + batchId + '/recall', method: 'POST',
        data: { reason: reason }
      }).then(function () {
        self._batchBusy = false;
        wx.showToast({ title: '已召回', icon: 'success' });
        self.loadBatches();
        self.loadChecklist();
      }).catch(function (err) {
        self._batchBusy = false;
        wx.showToast({ title: (err && err.body && err.body.detail) || '召回失败：请确认网络后重试，或刷新批次状态，已下发请勿重复召回', icon: 'none' });
      });
    });
  },

  /** 销毁批次 */
  destroyBatch: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    if (this._batchBusy) return;
    ui.prompt({
      title: '确认销毁',
      content: '销毁为不可逆的食品安全操作，该批次库存将核销并登记报废。',
      placeholder: '请输入销毁原因（如：变质销毁）',
      value: '',
    }).then(function (reason) {
      if (reason === null || self._batchBusy) return;
      self._batchBusy = true;
      reason = (reason || '').trim() || '不合格销毁';
      app.request({
        url: '/food-safety/batches/' + batchId + '/destroy', method: 'POST',
        data: { reason: reason }
      }).then(function () {
        self._batchBusy = false;
        wx.showToast({ title: '已销毁', icon: 'success' });
        self.loadBatches();
        self.loadChecklist();
      }).catch(function (err) {
        self._batchBusy = false;
        wx.showToast({ title: (err && err.body && err.body.detail) || '销毁失败：请检查网络并刷新批次状态后重试，避免重复销毁登记', icon: 'none' });
      });
    });
  },

  /** 查看受影响订单（召回通知范围） */
  viewAffectedOrders: function (e) {
    var self = this;
    var batchId = e.currentTarget.dataset.id;
    wx.showLoading({ title: '查询中...' });
    app.request({ url: '/food-safety/batches/' + batchId + '/affected-orders' })
      .then(function (data) {
        wx.hideLoading();
        var records = (data && data.affected_records) || [];
        var remaining = (data && data.remaining_qty) || 0;
        if (records.length === 0) {
          ui.alert({
            title: '受影响订单',
            content: '该批次未关联到销售/退款订单；剩余库存 ' + remaining + '。',
          });
        } else {
          var lines = records.map(function (r) {
            return '• ' + (r.time ? TimeFormat.cstTime(r.time) + ' ' : '') + r.qty + (r.notes || '');
          });
          ui.alert({
            title: '受影响订单 ' + records.length + ' 笔',
            content: '剩余 ' + remaining + '。涉及订单：\n' + lines.join('\n'),
          });
        }
      })
      .catch(function (err) {
        wx.hideLoading();
        wx.showToast({ title: (err && err.body && err.body.detail) || '查询失败', icon: 'none' });
      });
  },

  getStatusLabel: function (s) { return STATUS_LABELS[s] || s; },
  getStatusColor: function (s) { return STATUS_COLORS[s] || 'muted'; },

  openStandBoard: function () {
    var haptic = require('../../utils/haptic');
    haptic.medium();
    this.setData({ showStandBoard: true });
  },

  closeStandBoard: function () {
    this.setData({ showStandBoard: false });
  },

  copyStandBoardText: function () {
    var stall = this.data.stallName || '本摊位';
    var cl = this.data.checklist;
    // N7 F-06：去掉「国家示范摊位 / 12 批次 100% 合格 / 批批有检测」等写死的
    // 虚构合规陈述，改为基于 /food-safety/daily-checklist 真实自查数据；无数据如实留空。
    var checkLine = cl
      ? ('• 今日自查（实时）：未快检 ' + (cl.uninspected_batches || 0) + ' 批 · 不合格 ' +
        ((cl.failed_inspections || []).length) + ' 批 · 过期 ' + (cl.expired_batches || 0) + ' 批')
      : '• 今日快检：以各批次实际录入的快检记录为准（暂无自查汇总）';
    var text = '【' + stall + ' · 食品安全信息公示】\n' +
      '• 溯源方式：扫码可查批次产地、供应商与快检记录\n' +
      checkLine + '\n' +
      '• 服务承诺：明码标价，缺斤短两即时赔\n' +
      '（本公示不含未经核实的合格率、认证评级或阴性结论）';
    wx.setClipboardData({
      data: text,
      success: function () {
        wx.showToast({ title: '公示文案已复制', icon: 'success' });
      }
    });
  }
});
