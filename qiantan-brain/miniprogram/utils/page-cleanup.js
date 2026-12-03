/**
 * 页面卸载统一清理（「全部修改」轮次）
 *
 * 小程序页面卸载时若仍有 setTimeout/setInterval 或全局网络监听存活，
 * 回调会对已销毁页面 setData / 弹窗，真机上表现为偶发报错与重复 toast。
 * 本模块提供一份可被所有页面复用的清理实现，页面只需在 onUnload 调用：
 *
 *   onUnload: function () { require('../../utils/page-cleanup').cleanup(this); }
 *
 * 设计约束：
 * - 只清理「本模块已知」的句柄名，不遍历页面对象，避免误动业务字段；
 * - clearTimeout 与 clearInterval 对同一种 id 都安全（不匹配时静默返回）；
 * - 全程 try-catch，任何一种句柄清理失败都不影响其它清理与页面卸载。
 */
var TIMER_KEYS = [
  '_pollTimer', '_searchTimer', '_orderKwTimer', '_undoTimer',
  '_recognizeTimer', '_purchaseHintTimer', '_paymentBannerTimer',
  '_toastTimer', '_streamTimer', '_refreshTimer', '_netTimer',
  '_batchTimer', '_countdownTimer',
  '_anchorTimer',        // A1-03：参谋页锚点高亮定时器
  '_clockTimer',         // 溯源页实时验证时钟定时器
  '_skeletonTimer',      // 首页骨架屏定时器
  '_loadTimer',          // 首页延迟加载定时器
  '_deactivateBackTimer',// 供应商详情操作延迟返回定时器
  '_compareSkuTimer',    // 供应商比价搜索定时器
  '_skuSearchTimer',     // 供应商详情 SKU 搜索防抖定时器
  '_backTimer',          // 摊位设置无权限延时回退定时器
  '_eslPreviewTimer',    // 设备管理价签预览重绘定时器
  '_pullFallbackTimer',  // 进销存流水下拉刷新兜底定时器
  '_customerOrderTimer', // POS 顾客扫码自助单驻留轮询定时器
  '_saysTimerId',        // 军师问数流式输出定时/取消句柄
  '_typingTimerId'       // 语音识别打字流式定时/取消句柄
];

// A1-03：兼容两类句柄——数值型 timer id 走 clearTimeout/clearInterval；
// streamText 等返回的 { cancel: fn } 对象句柄走 .cancel()。
// 数值 id 分支与历史行为完全一致，保证已接入 16 页向后兼容、不重复清理、不报错。
function clearHandle(id) {
  if (id && typeof id === 'object' && typeof id.cancel === 'function') {
    id.cancel();
  } else {
    clearTimeout(id);
    clearInterval(id);
  }
}

function clearTimers(page) {
  if (!page) return 0;
  var cleared = 0;
  TIMER_KEYS.forEach(function (key) {
    var id = page[key];
    if (!id) return;
    try {
      clearHandle(id);
      cleared += 1;
    } catch (e) {
      // 单个句柄异常不影响其它清理
    }
    page[key] = null;
  });
  if (page._itemSaveTimers && typeof page._itemSaveTimers === 'object') {
    Object.keys(page._itemSaveTimers).forEach(function (k) {
      var id = page._itemSaveTimers[k];
      if (!id) return;
      try {
        clearHandle(id);
        cleared += 1;
      } catch (e) {}
    });
    page._itemSaveTimers = {};
  }
  return cleared;
}

function cleanup(page) {
  if (!page) return { timers: 0, listener: false };
  var timers = clearTimers(page);
  var listener = false;
  if (page._netListener && typeof wx !== 'undefined' && wx.offNetworkStatusChange) {
    try {
      wx.offNetworkStatusChange(page._netListener);
      listener = true;
    } catch (e) {
      // 已注销或基础库不支持
    }
    page._netListener = null;
  }
  return { timers: timers, listener: listener };
}

module.exports = {
  cleanup: cleanup,
  clearTimers: clearTimers,
  TIMER_KEYS: TIMER_KEYS,
};
