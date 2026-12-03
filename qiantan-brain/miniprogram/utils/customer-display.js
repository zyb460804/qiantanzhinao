/**
 * 商用收银客显屏 (Customer Display) 驱动模块 — utils/customer-display.js
 *
 * 遵循标准 ESC/POS 客显协议（兼容顺风、拍档、顶尖、芯烨等主流 VFD 2行×20字 / LED 8位数字客显）。
 * 生成可直接通过蓝牙 BLE 特征值写入或串口输出的二进制指令（Uint8Array）。
 */

var CMD = {
  INIT: [0x1B, 0x40],             // ESC @ 初始化
  CLEAR: [0x0C],                  // CLR 清屏
  CURSOR_OFF: [0x1B, 0x5F, 0x00], // ESC _ 0 光标关闭
  CURSOR_ON: [0x1B, 0x5F, 0x01],  // ESC _ 1 光标开启
  RESET_LIGHTS: [0x1B, 0x73, 0x00]// ESC s 0 状态灯全灭
};

var STATUS_LIGHT = {
  ALL_OFF: 0,
  PRICE: 1,    // 单价
  TOTAL: 2,    // 总计
  PAYMENT: 3,  // 收款
  CHANGE: 4    // 找零
};

function stringToAsciiBytes(str) {
  var s = String(str || '');
  var bytes = [];
  for (var i = 0; i < s.length; i++) {
    var c = s.charCodeAt(i);
    bytes.push(c < 128 ? c : 0x20);
  }
  return bytes;
}

/**
 * 格式化金额数值（最多保留 2 位小数）
 */
function formatAmount(val) {
  var num = Number(val);
  if (isNaN(num)) num = 0;
  return num.toFixed(2);
}

/**
 * 构建初始化指令
 * @returns {Uint8Array}
 */
function init() {
  var bytes = [].concat(CMD.INIT, CMD.CLEAR, CMD.CURSOR_OFF, CMD.RESET_LIGHTS);
  return new Uint8Array(bytes);
}

/**
 * 构建清屏指令
 * @returns {Uint8Array}
 */
function clear() {
  var bytes = [].concat(CMD.CLEAR, CMD.RESET_LIGHTS);
  return new Uint8Array(bytes);
}

/**
 * 设置客显屏状态灯
 * @param {number} status 状态码 (0: 全灭, 1: 单价, 2: 总计, 3: 收款, 4: 找零)
 * @returns {Uint8Array}
 */
function setStatusLight(status) {
  var s = (status >= 0 && status <= 4) ? status : 0;
  return new Uint8Array([0x1B, 0x73, s]);
}

/**
 * 显示金额数据
 * 指令格式: ESC Q A <amount> CR
 * @param {number|string} amount 金额
 * @param {number} [statusLight] 对应点亮的状态灯 (1:单价, 2:总计, 3:收款, 4:找零)
 * @returns {Uint8Array}
 */
function displayAmount(amount, statusLight) {
  var str = formatAmount(amount);
  var ascii = stringToAsciiBytes(str);
  var bytes = [0x1B, 0x51, 0x41]; // ESC Q A
  for (var i = 0; i < ascii.length; i++) {
    bytes.push(ascii[i]);
  }
  bytes.push(0x0D); // CR (结束符)

  if (statusLight !== undefined && statusLight !== null) {
    var lightCmd = [0x1B, 0x73, statusLight & 0x07];
    bytes = lightCmd.concat(bytes);
  }

  return new Uint8Array(bytes);
}

/**
 * 显示单价
 */
function displayPrice(price) {
  return displayAmount(price, STATUS_LIGHT.PRICE);
}

/**
 * 显示总计应收
 */
function displayTotal(total) {
  return displayAmount(total, STATUS_LIGHT.TOTAL);
}

/**
 * 显示实收金额
 */
function displayPayment(paid) {
  return displayAmount(paid, STATUS_LIGHT.PAYMENT);
}

/**
 * 显示找零金额
 */
function displayChange(change) {
  return displayAmount(change, STATUS_LIGHT.CHANGE);
}

/**
 * 显示问候语或待机提示文字 (居中显示在 20 列或 8 列屏)
 * @param {string} [text] 提示语，默认 "WELCOME"
 * @returns {Uint8Array}
 */
function displayWelcome(text) {
  var msg = (text || 'WELCOME').toUpperCase();
  var bytes = [].concat(CMD.CLEAR, CMD.RESET_LIGHTS);
  var ascii = stringToAsciiBytes(msg);
  for (var i = 0; i < ascii.length; i++) {
    bytes.push(ascii[i]);
  }
  return new Uint8Array(bytes);
}

module.exports = {
  CMD: CMD,
  STATUS_LIGHT: STATUS_LIGHT,
  init: init,
  clear: clear,
  setStatusLight: setStatusLight,
  displayAmount: displayAmount,
  displayPrice: displayPrice,
  displayTotal: displayTotal,
  displayPayment: displayPayment,
  displayChange: displayChange,
  displayWelcome: displayWelcome
};
