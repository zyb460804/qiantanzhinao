/**
 * 收款确定性反馈（N9 · F1，参考微信收款商业版 / 收款小账本「到账语音播报」）
 *
 * 现已对接入统一经营音频广播调度引擎 utils/broadcast.js，保持 100% 向后兼容。
 *
 * 三层反馈，任一层缺失都不阻断收款主链路：
 *   ① 语音：微信同声传译插件可用且开关打开时播报（插件需后台配置，未配置自动降级）
 *   ② 触觉：wx.vibrateShort，低版本基础库静默失败
 *   ③ 视觉：回调交页面渲染「已收 ¥X」到账卡（由页面负责定时收起与卸载清理）
 *
 * 开关存本地 storage，不新增后端表、不改 app.json、不依赖任何网络请求。
 */
var broadcast = require('./broadcast');

module.exports = {
  isEnabled: broadcast.isAudioEnabled,
  setEnabled: broadcast.setAudioEnabled,
  formatAmount: broadcast.formatAmount,
  announce: broadcast.announcePayment,
};
