/**
 * 经营音频广播调度引擎 — utils/broadcast.js
 *
 * 核心特性：
 *   1. 优先级互斥队列 (Mutex Queue)：避免连续收款或事件并发导致叠音、破音或吞字。
 *   2. 三级确定性降级反馈：
 *      ① 语音：微信同声传译 TTS（插件可用且开关开启）
 *      ② 触觉：wx.vibrateShort 硬件马达震动（medium/success/light）
 *      ③ 视觉：页面监听回调渲染到账浮条/横幅，100% 确保经营态有感知。
 *   3. 零外部网络依赖：本地事件驱动，纯前端单机离线运行。
 */

var TTS = require('./tts');
var haptic = require('./haptic');
var storage = require('./storage');

var BROADCAST_KEY = storage.KEYS.BROADCAST_ENABLED || 'qt_broadcast_audio_enabled';
var LEGACY_PAYMENT_KEY = 'qt_payment_voice_enabled';

var EVENTS = {
  PAYMENT_RECEIVED: 'PAYMENT_RECEIVED',   // POS 开单收款 (最高优先级)
  CUSTOMER_ORDER:   'CUSTOMER_ORDER',     // 新到顾客自助点单 (高优先级)
  TARGET_ACHIEVED:  'TARGET_ACHIEVED',    // 每日营收目标突破 (中优先级)
  DAILY_BRIEFING:   'DAILY_BRIEFING',     // 晨间/暮间经营快报 (低优先级)
  VOICE_ASSIST:     'VOICE_ASSIST'        // 长辈关怀模式操作语音复读 (低/即时优先级)
};

var _queue = [];
var _isPlaying = false;
var _listeners = [];
var _audioEnabled = true;

function isAudioEnabled() {
  try {
    if (typeof wx === 'undefined' || typeof wx.getStorageSync !== 'function') {
      return _audioEnabled;
    }
    var val = wx.getStorageSync(BROADCAST_KEY);
    if (val !== undefined && val !== null && val !== '') {
      return val !== false;
    }
    // 兼容历史收款语音开关
    var leg = wx.getStorageSync(LEGACY_PAYMENT_KEY);
    if (leg !== undefined && leg !== null && leg !== '') {
      return leg !== false;
    }
    return _audioEnabled;
  } catch (e) {
    return _audioEnabled;
  }
}

function setAudioEnabled(enabled) {
  var b = !!enabled;
  _audioEnabled = b;
  try {
    if (typeof wx !== 'undefined' && typeof wx.setStorageSync === 'function') {
      wx.setStorageSync(BROADCAST_KEY, b);
      wx.setStorageSync(LEGACY_PAYMENT_KEY, b);
    }
  } catch (e) {}
  return isAudioEnabled();
}

function formatAmount(value) {
  var n = Number(value);
  if (!isFinite(n) || n < 0) n = 0;
  return (Math.round(n * 100) / 100).toFixed(2).replace(/\.?0+$/, '');
}

/**
 * 注册广播事件监听器（视觉横幅 / 页面级响应）
 * @param {Function} fn 回调函数，接收 { event, text, payload }
 * @returns {Function} 取消订阅函数
 */
function onBroadcast(fn) {
  if (typeof fn === 'function') {
    _listeners.push(fn);
  }
  return function () {
    _listeners = _listeners.filter(function (f) { return f !== fn; });
  };
}

/**
 * 广播一条经营消息
 * @param {string} event 事件类型 (见 EVENTS)
 * @param {Object} [payload] 数据载荷 { amount, title, text }
 * @param {Object} [options] 配置项 { priority: 1|2|3, onVisual: Function }
 * @returns {Promise<{text: string, spoken: boolean, vibrated: boolean}>}
 */
function broadcast(event, payload, options) {
  options = options || {};
  payload = payload || {};
  var title = payload.title || '';
  var text = payload.text || '';
  var amount = payload.amount;

  // 1. 组合播报标准文案
  var speechText = '';
  if (event === EVENTS.PAYMENT_RECEIVED) {
    speechText = '本店收款' + formatAmount(amount) + '元';
  } else if (event === EVENTS.CUSTOMER_ORDER) {
    speechText = '新到顾客自助点单，请及时确认';
  } else if (event === EVENTS.TARGET_ACHIEVED) {
    speechText = '恭喜！今日营业额已突破' + (amount != null ? amount : '') + '元，达成经营目标！';
  } else if (event === EVENTS.DAILY_BRIEFING) {
    speechText = text || title || '今日经营快报';
  } else {
    speechText = text || title || '';
  }

  var result = {
    text: speechText,
    spoken: false,
    vibrated: false
  };

  // 2. 触发页面级视觉回调 (Level 3 保底)
  var visualData = {
    event: event,
    text: speechText,
    amount: formatAmount(amount),
    payload: payload
  };

  _listeners.forEach(function (fn) {
    try { fn(visualData); } catch (err) {}
  });

  if (typeof options.onVisual === 'function') {
    try {
      options.onVisual({ amount: formatAmount(amount), text: speechText });
    } catch (err) {}
  }

  // 3. 触觉震动反馈 (Level 2 降级)
  try {
    if (event === EVENTS.PAYMENT_RECEIVED) {
      haptic.medium();
      result.vibrated = true;
    } else if (event === EVENTS.TARGET_ACHIEVED) {
      haptic.success();
      result.vibrated = true;
    } else if (event === EVENTS.CUSTOMER_ORDER) {
      haptic.light();
      result.vibrated = true;
    } else {
      haptic.selection();
      result.vibrated = true;
    }
  } catch (e) {}

  // 4. 语音朗读通道 (Level 1 优先)
  if (!isAudioEnabled() || !TTS.isAvailable() || !speechText) {
    return Promise.resolve(result);
  }

  var defaultPriority = (event === EVENTS.PAYMENT_RECEIVED) ? 1 :
                        (event === EVENTS.CUSTOMER_ORDER || event === EVENTS.TARGET_ACHIEVED) ? 2 : 3;
  var prio = options.priority != null ? options.priority : defaultPriority;

  return new Promise(function (resolve) {
    _queue.push({
      text: speechText,
      priority: prio,
      result: result,
      resolve: resolve
    });
    // 按优先级升序排序（数值越小越靠前）
    _queue.sort(function (a, b) { return a.priority - b.priority; });
    _drainQueue();
  });
}

function _drainQueue() {
  if (_isPlaying || !_queue.length) return;
  _isPlaying = true;
  var current = _queue.shift();

  TTS.speak(current.text)
    .then(function () {
      current.result.spoken = true;
      current.resolve(current.result);
    })
    .catch(function () {
      current.result.spoken = false;
      current.resolve(current.result);
    })
    .finally(function () {
      _isPlaying = false;
      // 间隔 350ms 防破音重叠
      setTimeout(_drainQueue, 350);
    });
}

/**
 * 快捷方法：收款播报（兼容原 payment-feedback 签名）
 */
function announcePayment(amount, onVisual) {
  return broadcast(EVENTS.PAYMENT_RECEIVED, { amount: amount }, {
    priority: 1,
    onVisual: onVisual
  });
}

/**
 * 快捷方法：日目标达成播报
 */
function announceTarget(amount) {
  return broadcast(EVENTS.TARGET_ACHIEVED, { amount: amount }, { priority: 2 });
}

/**
 * 快捷方法：新点单到达播报
 */
function announceOrder(payload) {
  return broadcast(EVENTS.CUSTOMER_ORDER, payload, { priority: 2 });
}

/**
 * 快捷方法：晨报/暮报朗读
 */
function announceBriefing(text) {
  return broadcast(EVENTS.DAILY_BRIEFING, { text: text }, { priority: 3 });
}

/**
 * 快捷方法：长辈关怀模式按键/触控语音辅助复读
 */
function speakAssistance(text) {
  return broadcast(EVENTS.VOICE_ASSIST, { text: String(text || '') }, { priority: 3 });
}

module.exports = {
  EVENTS: EVENTS,
  broadcast: broadcast,
  announcePayment: announcePayment,
  announceTarget: announceTarget,
  announceOrder: announceOrder,
  announceBriefing: announceBriefing,
  speakAssistance: speakAssistance,
  isAudioEnabled: isAudioEnabled,
  setAudioEnabled: setAudioEnabled,
  formatAmount: formatAmount,
  onBroadcast: onBroadcast
};
