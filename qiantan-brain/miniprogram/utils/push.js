/**
 * 经营日报主动触达 · 订阅消息封装（PRD: docs/prd-daily-report-push.md R2/R4/R5）
 *
 * 职责：
 *   - requestPushConsent(opts?): 在「自然授权时机」（语音记账确认入库后 / 参谋页首个
 *     卡片交互时——须有用户手势，真机 requestSubscribeMessage 才弹得出来）
 *     申请一次性订阅授权（wx.requestSubscribeMessage），并把结果上报 POST /push/consent。
 *     用户明确拒绝 → 本地记 declined；用户允许 → 本地记 accepted（P1-3：均不再重复弹）。
 *   - setEnabled(bool): 「我的」页经营提醒开关 → PUT /push/settings（PRD R5）。
 *   - fetchStatus(): 读 GET /push/status（开关 + 剩余配额），失败默认开（R5 默认开启，
 *     后端未就绪时不拦自然授权时机）。
 *   - setAdvisorAnchor / takeAdvisorAnchor: R4 落地锚点中转。switchTab 不能带 query，
 *     首页日报卡片 → 参谋页的建议定位经 storage 传递；订阅消息点击则直接走
 *     advisor 页 onLoad options.recommendation_id。
 *
 * 容错约定：所有后端交互失败一律静默（另一 Agent 并行开发后端，未就绪期间前端
 * 不弹错、不阻塞页面）；requestPushConsent 永远 resolve、永不 reject，调用方无需 catch。
 */

// ============================================================================
// 订阅消息模板 ID —— 微信公众平台申请后替换
// 路径：微信公众平台 → 小程序后台 → 功能 → 订阅消息 → 申请新模板（「业务通知」类），
// 审核通过后把模板 ID 填到 SUBSCRIBE_TMPL_ID。占位值期间 wx.requestSubscribeMessage
// 会走 fail 分支（如 errCode 20001 模板无效），封装内已静默处理、不记 declined，
// 替换真实 ID 后自然时机弹窗即恢复生效，无需改其他代码。
// ============================================================================
var SUBSCRIBE_TMPL_ID = 'TMPL_PLACEHOLDER_REPLACE_AFTER_MP_APPLY';

// 本地存储键（utils/storage.js 登记制外的增量键，集中在本文件内避免字面量漂移）
var STORAGE_KEY = {
  // 用户在授权弹窗点过「拒绝」→ 永不再弹（PRD R2）
  DECLINED: 'qt_push_declined',
  // 用户在授权弹窗点过「允许」→ 不再重复弹（P1-3：voice accept 后 advisor 首进不再弹；
  // 剩余配额仍可从 GET /push/status 查询，暂不放开重弹）
  ACCEPTED: 'qt_push_accepted',
  // 参谋页「首次进入已问过一次」标记（PRD R2 时机②，问过就不再问）
  ADVISOR_ASKED_ONCE: 'qt_push_advisor_asked_once',
  // R4 落地锚点（switchTab 不能带参，经 storage 中转，take 后即清）
  ADVISOR_ANCHOR: 'qt_advisor_anchor',
};

function getAppSafe() {
  try { return getApp(); } catch (e) { return null; }
}

/** 用户是否已明确拒绝过订阅授权（拒绝过则任何自然时机都不再弹） */
function isDeclined() {
  try { return !!wx.getStorageSync(STORAGE_KEY.DECLINED); } catch (e) { return false; }
}

function markDeclined() {
  try { wx.setStorageSync(STORAGE_KEY.DECLINED, true); } catch (e) {}
}

/** 用户是否已允许过订阅授权（允许过则任何自然时机都不再重复弹；配额仍可查 /push/status） */
function isAccepted() {
  try { return !!wx.getStorageSync(STORAGE_KEY.ACCEPTED); } catch (e) { return false; }
}

function markAccepted() {
  try { wx.setStorageSync(STORAGE_KEY.ACCEPTED, true); } catch (e) {}
}

/**
 * 读后端推送开关 GET /push/status。
 * resolves { enabled: boolean, quota_remaining: number }
 * 失败默认开：R5 约定开关默认开启，且后端未就绪不应拦截前端的自然授权时机。
 */
function fetchStatus() {
  var app = getAppSafe();
  if (!app) return Promise.resolve({ enabled: true, quota_remaining: 0 });
  return app.request({ url: '/push/status' }).then(function (d) {
    return {
      enabled: !!(d && d.enabled !== false),
      quota_remaining: (d && Number(d.quota_remaining)) || 0,
    };
  }).catch(function () {
    return { enabled: true, quota_remaining: 0 };
  });
}

/** 授权结果上报 POST /push/consent（fire-and-forget，失败静默不重试） */
function reportConsent(accepted) {
  var app = getAppSafe();
  if (!app) return;
  app.request({
    url: '/push/consent',
    method: 'POST',
    data: { accepted: !!accepted },
  }).catch(function () { /* 静默：后端未就绪/断网不影响主流程 */ });
}

/**
 * 申请一次性订阅授权（PRD R2）。
 * 前置条件（都满足才弹）：
 *   ① 本地 declined / accepted 未标记（拒绝过永不再弹；允许过不重复弹，P1-3）；
 *   ② 后端推送开关开启（GET /push/status，失败视为开启）。
 * opts.onAsked（可选）：对话框真实弹出且用户已应答（requestSubscribeMessage 的
 *   success 回调）时触发一次——advisor 页时机②用它回写 markAdvisorAskedOnce，
 *   弹窗没真正弹出来（fail/跳过）就不算消费掉这次时机。
 * 弹窗结果：
 *   accept → markAccepted（P1-3：允许过不再重复弹）+ POST /push/consent {accepted:true}；
 *   reject → 本地 markDeclined + POST /push/consent {accepted:false}；
 *   fail（模板 ID 占位/无用户手势等）→ 静默，不记 declined（替换模板 ID 后仍可再弹）。
 * 返回 Promise，恒 resolve：{ skipped?|accepted?|error? }，调用方无需 catch。
 */
function requestPushConsent(opts) {
  var onAsked = (opts && typeof opts.onAsked === 'function') ? opts.onAsked : null;
  return new Promise(function (resolve) {
    if (isDeclined()) { resolve({ skipped: 'declined' }); return; }
    if (isAccepted()) { resolve({ skipped: 'accepted' }); return; }
    fetchStatus().then(function (st) {
      if (!st.enabled) { resolve({ skipped: 'disabled' }); return; }
      wx.requestSubscribeMessage({
        tmplIds: [SUBSCRIBE_TMPL_ID],
        success: function (res) {
          // 对话框真实弹出且用户已应答：本次时机已消费，先回写调用方的「问过」标记
          if (onAsked) { try { onAsked(); } catch (e) { /* 标记写入失败不影响上报 */ } }
          var state = res ? res[SUBSCRIBE_TMPL_ID] : '';
          if (state === 'accept') {
            markAccepted();       // P1-3：允许过就不再重复弹
            reportConsent(true);
            resolve({ accepted: true });
          } else if (state === 'reject') {
            markDeclined();       // PRD R2：拒绝后不再弹
            reportConsent(false);
            resolve({ accepted: false });
          } else {
            // errMsg 成功但模板状态缺失（如被平台禁用）：按未授权处理，不记 declined
            resolve({ skipped: 'no-state' });
          }
        },
        fail: function (err) {
          // 占位模板 ID / 无用户手势会走到这里：静默，不打扰记账/参谋主流程
          resolve({ error: err });
        },
      });
    }).catch(function () { resolve({ skipped: 'status-error' }); });
  });
}

/**
 * 经营提醒开关（PRD R5）→ PUT /push/settings {enabled}。
 * 关闭后：后端不再推送，且 requestPushConsent 的 status.enabled 前置会拦住后续弹窗；
 * 首页日报卡片不依赖授权，不受影响。
 */
function setEnabled(enabled) {
  var app = getAppSafe();
  if (!app) return Promise.reject(new Error('app unavailable'));
  return app.request({
    url: '/push/settings',
    method: 'PUT',
    data: { enabled: !!enabled },
  });
}

/* ── 参谋页「首次进入已问过」标记（PRD R2 时机②）── */

function isAdvisorAskedOnce() {
  try { return !!wx.getStorageSync(STORAGE_KEY.ADVISOR_ASKED_ONCE); } catch (e) { return false; }
}

function markAdvisorAskedOnce() {
  try { wx.setStorageSync(STORAGE_KEY.ADVISOR_ASKED_ONCE, true); } catch (e) {}
}

/* ── R4 落地锚点中转（switchTab 不能带 query，经 storage 传递，take 即清）── */

/** 写入锚点：recommendation_id 优先，退化为建议对应商品名 */
function setAdvisorAnchor(anchor) {
  try { wx.setStorageSync(STORAGE_KEY.ADVISOR_ANCHOR, String(anchor || '')); } catch (e) {}
}

/** 读取并清除锚点（advisor 页 onShow 消费；无锚点返回空串） */
function takeAdvisorAnchor() {
  try {
    var v = wx.getStorageSync(STORAGE_KEY.ADVISOR_ANCHOR);
    if (v) wx.removeStorageSync(STORAGE_KEY.ADVISOR_ANCHOR);
    return v || '';
  } catch (e) { return ''; }
}

module.exports = {
  SUBSCRIBE_TMPL_ID: SUBSCRIBE_TMPL_ID,
  isDeclined: isDeclined,
  isAccepted: isAccepted,
  markAccepted: markAccepted,
  fetchStatus: fetchStatus,
  requestPushConsent: requestPushConsent,
  setEnabled: setEnabled,
  isAdvisorAskedOnce: isAdvisorAskedOnce,
  markAdvisorAskedOnce: markAdvisorAskedOnce,
  setAdvisorAnchor: setAdvisorAnchor,
  takeAdvisorAnchor: takeAdvisorAnchor,
};
