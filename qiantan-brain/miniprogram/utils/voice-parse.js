/**
 * 语音解析结果归一化 — 纯函数模块，不依赖 wx/getApp，可在 Node 环境单测。
 *
 * 抽取自 pages/voice/voice.js 的 _extractEvents / _isUnrecognizableEvent，
 * 以及 _applyParsed 中与 setData 无关的决策部分（合并为 decideParsedState）。
 * 行为与原页面实现逐行一致：
 *   - 后端契约：多意图时 data.events 为数组（length>1，event=events[0] 兼容），
 *     单意图/旧版后端仅有 data.parsed。统一归一化成带 _key/_confirmed 的事件数组，
 *     缺 voice_log_id 时回填外层 data.voice_log_id。
 *   - QA-36：无意义文本（如「哈哈哈哈哈」）解析出的空事件不允许按 success 态渲染。
 *   - 五类事件（purchase/sale/waste/expense/credit）走同一套归一化；
 *     credit（赊账/回款）契约只有 total_amount + party_name，数量缺失不影响判定。
 */

/** 置信度阈值：单条/多条事件统一口径，低于此值不进 success 态。 */
var CONFIDENT_THRESHOLD = 0.8;

/**
 * 把 upload / parse-text 响应统一成事件数组。
 * 单条 → [one]（页面侧 parsedEvents 保持 null 走旧渲染）；多条 → 逐笔数组；
 * data 为空 / 既无 events 也无 parsed 时返回 []（页面侧落 error 态）。
 * 每个事件均为浅拷贝，附 _key（wx:key 用）与 _confirmed=false（逐笔确认标记）。
 * @param {object} data - 后端响应
 * @returns {Array<object>}
 */
function extractEvents(data) {
  if (!data) return [];
  var raw = data.events;
  var list = [];
  var i;
  if (Array.isArray(raw) && raw.length > 0) {
    for (i = 0; i < raw.length; i++) {
      if (!raw[i]) continue;
      var ev = Object.assign({}, raw[i]);
      if (!ev.voice_log_id && data.voice_log_id) ev.voice_log_id = data.voice_log_id;
      ev._key = ev.voice_log_id || ('ev-' + i);
      ev._confirmed = false;
      list.push(ev);
    }
  } else if (data.parsed || data.event) {
    var one = Object.assign({}, data.parsed || data.event);
    if (!one.voice_log_id && data.voice_log_id) one.voice_log_id = data.voice_log_id;
    one._key = one.voice_log_id || 'ev-0';
    one._confirmed = false;
    list.push(one);
  }
  return list;
}

/**
 * QA-36 判定：事件是否属于「未能识别」。
 * 口径：无商品，或数量与金额全空（支出/credit 类契约只有 total_amount，不受影响），
 * 或置信度 < 0.8。此类事件不给 success 态。
 * @param {object} ev - 归一化后的事件
 * @returns {boolean}
 */
function isUnrecognizableEvent(ev) {
  if (!ev) return true;
  var isEmpty = function (v) { return v === undefined || v === null || v === ''; };
  var noProduct = !ev.product;
  var noQtyAndAmount = isEmpty(ev.quantity) && isEmpty(ev.total_amount);
  var lowConfidence = !(Number(ev.confidence) >= CONFIDENT_THRESHOLD);
  return noProduct || noQtyAndAmount || lowConfidence;
}

/**
 * 解析结果的纯决策部分（原 _applyParsed 的计算段）：
 * 依据事件数组算出页面需要的 state / warning / unrecognized。
 *   events 为空      → { state: 'error', ... }（页面侧 setData({state:'error'}) 后返回）
 *   多条             → allConfident ? 'success' : 'confirm_needed'
 *   单条未识别(QA-36) → 'confirm_needed' + 补默认 warning
 *   单条其余         → allConfident ? (defaultState || 'success') : 'confirm_needed'
 * @param {object} data - 后端响应
 * @param {string} [defaultState] - 单条高置信时的默认态（parseText 传 'success'）
 * @returns {{events: Array, state: string, warning: string, unrecognized: boolean}}
 */
function decideParsedState(data, defaultState) {
  var events = extractEvents(data);
  if (events.length === 0) {
    return { events: events, state: 'error', warning: '', unrecognized: false };
  }
  var allConfident = true;
  for (var i = 0; i < events.length; i++) {
    if ((events[i].confidence || 0) < CONFIDENT_THRESHOLD || (events[i].missing_fields || []).length > 0) {
      allConfident = false; break;
    }
  }
  // QA-36：单条事件缺关键字段或低置信时按「未能识别」呈现——不给 success 态
  // （此前 parseText 传入的 defaultState('success') 会覆盖 missing/confidence 判断），
  // 提示条引导摊主核对卡片或重说；卡片仍可点「修改内容」走纠错链路。
  var unrecognized = events.length === 1 && isUnrecognizableEvent(events[0]);
  var state = events.length > 1
    ? (allConfident ? 'success' : 'confirm_needed')
    : (unrecognized
      ? 'confirm_needed'
      : (allConfident ? (defaultState || 'success') : 'confirm_needed'));
  var warning = data.warning || '';
  if (unrecognized && !warning) {
    warning = '这句没认出有效内容（缺商品/数量/金额），请点「修改内容」补全，或重新说一遍';
  }
  return { events: events, state: state, warning: warning, unrecognized: unrecognized };
}

module.exports = {
  CONFIDENT_THRESHOLD: CONFIDENT_THRESHOLD,
  extractEvents: extractEvents,
  isUnrecognizableEvent: isUnrecognizableEvent,
  decideParsedState: decideParsedState,
};
