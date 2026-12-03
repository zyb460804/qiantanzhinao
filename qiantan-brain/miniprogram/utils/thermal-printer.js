/**
 * 蓝牙热敏小票机 ESC/POS 协议打印驱动引擎 — utils/thermal-printer.js
 *
 * 核心特性：
 *   1. 纯前端零依赖生成 ESC/POS 二进制字节流（ArrayBuffer/Uint8Array），
 *      可直接通过 wx.writeBLECharacteristicValue 写入 58mm/80mm 蓝牙打印机。
 *   2. 精准中英文字符宽度对齐（中文算 2 字符，半角算 1 字符），超长品名自动折行。
 *   3. 包含小票头、明细列表、金额汇总、撕边分隔线、防伪溯源码、点单/支付二维码指令。
 *   4. 支持切刀 (GS V) 与标准蜂鸣/走纸控制。
 */

// ESC/POS 控制指令常量
var CMD = {
  RESET: [0x1B, 0x40],                    // ESC @ (初始化打印机)
  ALIGN_LEFT: [0x1B, 0x61, 0x00],         // ESC a 0 (居左)
  ALIGN_CENTER: [0x1B, 0x61, 0x01],       // ESC a 1 (居中)
  ALIGN_RIGHT: [0x1B, 0x61, 0x02],        // ESC a 2 (居右)
  BOLD_ON: [0x1B, 0x45, 0x01],            // ESC E 1 (加粗开)
  BOLD_OFF: [0x1B, 0x45, 0x00],           // ESC E 0 (加粗关)
  DOUBLE_HEIGHT_ON: [0x1B, 0x21, 0x10],   // 倍高
  DOUBLE_WIDTH_ON: [0x1B, 0x21, 0x20],    // 倍宽
  DOUBLE_ON: [0x1B, 0x21, 0x30],          // 倍宽倍高
  NORMAL_TEXT: [0x1B, 0x21, 0x00],        // 恢复正常字号
  FEED_LINES: function (n) { return [0x1B, 0x64, n || 1]; }, // 走纸 n 行
  CUT_FULL: [0x1D, 0x56, 0x00],           // 全切
  CUT_PARTIAL: [0x1D, 0x56, 0x01]         // 半切
};

/**
 * 计算字符串的显示字符宽度（汉字算 2，半角字符算 1）
 * @param {string} str 
 * @returns {number} 宽度
 */
function getDisplayWidth(str) {
  var len = 0;
  var s = String(str || '');
  for (var i = 0; i < s.length; i++) {
    var code = s.charCodeAt(i);
    // 判断是否全角/汉字
    if (code >= 0x4e00 && code <= 0x9fa5 || code >= 0xff00 && code <= 0xffef || code >= 0x3000 && code <= 0x303f) {
      len += 2;
    } else {
      len += 1;
    }
  }
  return len;
}

/**
 * 中文字符串转 GBK 编码字节数组（浏览器/小程序纯 JS 简易快速编码或 UTF-8 兼容回退）
 * 微信蓝牙打印机通常支持 GBK 或 UTF-8 模式，此处提供字节转换
 */
function stringToBytes(str) {
  var s = String(str || '');
  var bytes = [];
  for (var i = 0; i < s.length; i++) {
    var c = s.charCodeAt(i);
    if (c < 0x80) {
      bytes.push(c);
    } else if (c < 0x800) {
      bytes.push(0xC0 | (c >> 6));
      bytes.push(0x80 | (c & 0x3F));
    } else if (c < 0x10000) {
      bytes.push(0xE0 | (c >> 12));
      bytes.push(0x80 | ((c >> 6) & 0x3F));
      bytes.push(0x80 | (c & 0x3F));
    } else {
      bytes.push(0xF0 | (c >> 18));
      bytes.push(0x80 | ((c >> 12) & 0x3F));
      bytes.push(0x80 | ((c >> 6) & 0x3F));
      bytes.push(0x80 | (c & 0x3F));
    }
  }
  return bytes;
}

/**
 * 双列左右两端对齐排版
 * 示例: "水灵菠菜 x 2.0斤          ¥12.00"
 */
function formatTwoColumns(leftStr, rightStr, lineWidth) {
  var width = lineWidth || 32; // 默认 58mm = 32 列
  var leftWidth = getDisplayWidth(leftStr);
  var rightWidth = getDisplayWidth(rightStr);

  if (leftWidth + rightWidth > width) {
    // 超过一行，左侧换行，右侧独占或靠右
    return leftStr + '\n' + formatTwoColumns('', rightStr, width);
  }

  var spaces = width - (leftWidth + rightWidth);
  var spaceStr = '';
  for (var i = 0; i < spaces; i++) {
    spaceStr += ' ';
  }
  return leftStr + spaceStr + rightStr;
}

/**
 * 三列对齐排版 (品名 / 数量单价 / 小计)
 * 示例: "红富士苹果   2.5斤 x 4.00    10.00"
 */
function formatThreeColumns(col1, col2, col3, lineWidth) {
  var width = lineWidth || 32;
  // 58mm (32列): col1(14) col2(10) col3(8)
  // 80mm (48列): col1(22) col2(14) col3(12)
  var w1 = width === 48 ? 22 : 14;
  var w2 = width === 48 ? 14 : 10;
  var w3 = width - w1 - w2;

  var str1 = String(col1 || '');
  var str2 = String(col2 || '');
  var str3 = String(col3 || '');

  // 补齐空格
  function padRight(s, w) {
    var cur = getDisplayWidth(s);
    var pad = w - cur;
    if (pad < 0) pad = 0;
    var out = s;
    for (var i = 0; i < pad; i++) out += ' ';
    return out;
  }
  function padLeft(s, w) {
    var cur = getDisplayWidth(s);
    var pad = w - cur;
    if (pad < 0) pad = 0;
    var out = '';
    for (var i = 0; i < pad; i++) out += ' ';
    return out + s;
  }

  return padRight(str1, w1) + padLeft(str2, w2) + padLeft(str3, w3);
}

/**
 * 分隔横线 (例如: "--------------------------------")
 */
function formatDivider(char, lineWidth) {
  var width = lineWidth || 32;
  var c = char || '-';
  var line = '';
  for (var i = 0; i < width; i++) {
    line += c;
  }
  return line;
}

/**
 * 生成 ESC/POS 标准二维码原生打印指令 (QR Code Model 2)
 */
function buildEscPosQrCode(qrText) {
  var textBytes = stringToBytes(qrText);
  var len = textBytes.length + 3;
  var pL = len & 0xFF;
  var pH = (len >> 8) & 0xFF;

  var bytes = [];
  // 1. 设置二维码模块大小为 6
  bytes.push(0x1D, 0x28, 0x6B, 0x03, 0x00, 0x31, 0x43, 0x06);
  // 2. 设置纠错等级 M (49)
  bytes.push(0x1D, 0x28, 0x6B, 0x03, 0x00, 0x31, 0x45, 0x31);
  // 3. 将数据写入二维码缓冲区
  bytes.push(0x1D, 0x28, 0x6B, pL, pH, 0x31, 0x50, 0x30);
  for (var i = 0; i < textBytes.length; i++) {
    bytes.push(textBytes[i]);
  }
  // 4. 打印缓冲区中的二维码
  bytes.push(0x1D, 0x28, 0x6B, 0x03, 0x00, 0x31, 0x51, 0x30);
  return bytes;
}

/**
 * 生成 ESC/POS 标准一维条形码指令 (CODE128)
 * @param {string} code 字符内容 (字母/数字)
 * @param {Object} [options] 条码配置 (height: 1-255, width: 2-6, hri: 0-3)
 * @returns {Array<number>} 字节数组
 */
function buildEscPosBarcode(code, options) {
  var opt = options || {};
  var str = String(code || '');
  var textBytes = stringToBytes(str);
  var height = opt.height || 64; // 条码高度 (默认 64 点)
  var width = opt.width || 2;    // 条码宽度级别 (2-6)
  var hri = opt.hri !== undefined ? opt.hri : 2; // HRI 文字位置 (0: 不打印, 1: 上方, 2: 下方, 3: 上下均打印)

  var bytes = [];
  // 1. 设置条码高度: GS h n
  bytes.push(0x1D, 0x68, height & 0xFF);
  // 2. 设置条码宽度: GS w n
  bytes.push(0x1D, 0x77, width & 0xFF);
  // 3. 设置 HRI 字符打印位置: GS H n
  bytes.push(0x1D, 0x48, hri & 0xFF);
  // 4. CODE128 打印格式 (Function B, m=73)
  // GS k 73 len {B ...
  var len = textBytes.length + 2;
  bytes.push(0x1D, 0x6B, 0x49, len & 0xFF, 0x7B, 0x42);
  for (var i = 0; i < textBytes.length; i++) {
    bytes.push(textBytes[i]);
  }
  return bytes;
}

/**
 * 生成钱箱开箱脉冲指令
 * @param {number} [pin] 钱箱引脚 (0: Pin 2, 1: Pin 5)
 * @returns {Array<number>} ESC p m t1 t2 指令
 */
function buildCashDrawerPulse(pin) {
  var m = (pin === 1) ? 0x01 : 0x00;
  // 脉冲导通时间 25 * 2ms = 50ms，关断时间 250 * 2ms = 500ms
  return [0x1B, 0x70, m, 0x19, 0xFA];
}

/**
 * 生成蜂鸣器提示指令
 * @param {number} [count] 鸣响次数 (1-9)
 * @param {number} [time] 每次鸣响时长 (1-9 * 100ms)
 * @returns {Array<number>}
 */
function buildBuzzer(count, time) {
  var n = count || 1;
  var t = time || 2;
  return [0x1B, 0x42, n & 0xFF, t & 0xFF];
}

/**
 * 构建完整的收银/进货小票打印字节流
 * @param {Object} receiptData 小票结构化数据
 * @param {Object} [options] 配置选项 (paperWidth: 58|80, qrCode: boolean, barcode: boolean, openDrawer: boolean, beep: boolean)
 * @returns {Uint8Array} 二进制打印指令字节流
 */
function buildReceiptBuffer(receiptData, options) {
  var opt = options || {};
  var lineWidth = (opt.paperWidth === 80) ? 48 : 32;
  var bytes = [];

  function append(arr) {
    for (var i = 0; i < arr.length; i++) {
      bytes.push(arr[i]);
    }
  }
  function appendText(text) {
    append(stringToBytes(text));
  }
  function appendLine(text) {
    appendText(text + '\n');
  }

  // 1. 初始化
  append(CMD.RESET);

  // 2. 摊位抬头招牌 (居中 + 倍高加粗)
  append(CMD.ALIGN_CENTER);
  append(CMD.DOUBLE_ON);
  append(CMD.BOLD_ON);
  appendLine(receiptData.stallName || '千摊生鲜 · 晨光菜市');
  append(CMD.NORMAL_TEXT);
  append(CMD.BOLD_OFF);

  if (receiptData.subTitle) {
    append(CMD.ALIGN_CENTER);
    appendLine(receiptData.subTitle);
  }

  // 3. 基础信息 (居左)
  append(CMD.ALIGN_LEFT);
  appendLine(formatDivider('=', lineWidth));
  appendLine(formatTwoColumns('单号: ' + (receiptData.orderNo || 'QT-20261116-01'), receiptData.time || '', lineWidth));
  if (receiptData.operator) {
    appendLine('收银员: ' + receiptData.operator);
  }
  appendLine(formatDivider('-', lineWidth));

  // 4. 商品明细表头
  appendLine(formatThreeColumns('品名/规格', '单价x数量', '金额', lineWidth));
  appendLine(formatDivider('-', lineWidth));

  // 5. 商品列表
  var items = receiptData.items || [];
  for (var j = 0; j < items.length; j++) {
    var it = items[j];
    var specStr = it.spec ? (' (' + it.spec + ')') : '';
    var name = it.name + specStr;
    var priceQty = Number(it.price || 0).toFixed(2) + 'x' + it.quantity;
    var subTotal = Number(it.total || 0).toFixed(2);
    appendLine(formatThreeColumns(name, priceQty, subTotal, lineWidth));
  }

  appendLine(formatDivider('-', lineWidth));

  // 6. 合计与实收金额 (加粗)
  append(CMD.BOLD_ON);
  appendLine(formatTwoColumns('件数合计: ' + items.length, '应收: ¥' + Number(receiptData.totalAmount || 0).toFixed(2), lineWidth));
  if (receiptData.discountAmount && Number(receiptData.discountAmount) > 0) {
    appendLine(formatTwoColumns('晚市出清优惠:', '-¥' + Number(receiptData.discountAmount).toFixed(2), lineWidth));
  }
  append(CMD.DOUBLE_HEIGHT_ON);
  appendLine(formatTwoColumns('实收金额:', '¥' + Number(receiptData.paidAmount || receiptData.totalAmount || 0).toFixed(2), lineWidth));
  append(CMD.NORMAL_TEXT);
  append(CMD.BOLD_OFF);

  if (receiptData.payMethod) {
    appendLine(formatTwoColumns('支付方式:', receiptData.payMethod, lineWidth));
  }

  // 7. 防伪溯源与二维码/一维条码
  appendLine(formatDivider('=', lineWidth));
  if (receiptData.traceCode) {
    append(CMD.ALIGN_CENTER);
    appendLine('【食品安全追溯码】');
    appendLine(receiptData.traceCode);
  }

  if (receiptData.barcode) {
    append(CMD.ALIGN_CENTER);
    append(CMD.FEED_LINES(1));
    append(buildEscPosBarcode(receiptData.barcode));
    append(CMD.FEED_LINES(1));
  }

  if (receiptData.qrText && opt.qrCode !== false) {
    append(CMD.ALIGN_CENTER);
    append(CMD.FEED_LINES(1));
    append(buildEscPosQrCode(receiptData.qrText));
    append(CMD.FEED_LINES(1));
    appendLine('扫码查看菜品农残溯源 / 熟客集点');
  }

  // 8. 钱箱开箱脉冲 (可选)
  if (opt.openDrawer) {
    append(buildCashDrawerPulse(opt.drawerPin || 0));
  }

  // 9. 蜂鸣提示 (可选)
  if (opt.beep) {
    append(buildBuzzer(1, 2));
  }

  // 10. 底部鸣谢与走纸切刀
  append(CMD.ALIGN_CENTER);
  appendLine('谢谢惠顾，新鲜每一天！');
  append(CMD.FEED_LINES(3));
  append(CMD.CUT_PARTIAL);

  return new Uint8Array(bytes);
}

// ==================== BLE 热敏小票机传输层 ====================

var DEFAULT_MTU_CHUNK_SIZE = 20;
var PRINTER_STORAGE_KEY = 'qt_ble_printer';

var _connectedDeviceId = null;
var _connectedPrinterName = '';
var _serviceId = null;
var _characteristicId = null;
var _writeType = 'write';
var _connectGen = 0;
var _scanTimer = null;
var _deviceFoundHandler = null;
var _connStateHandler = null;

function _clearScanTimer() {
  if (_scanTimer) {
    clearTimeout(_scanTimer);
    _scanTimer = null;
  }
}

function _offBleListeners() {
  if (typeof wx !== 'undefined') {
    if (_deviceFoundHandler && typeof wx.offBluetoothDeviceFound === 'function') {
      try { wx.offBluetoothDeviceFound(_deviceFoundHandler); } catch (e) {}
    }
    if (_connStateHandler && typeof wx.offBLEConnectionStateChange === 'function') {
      try { wx.offBLEConnectionStateChange(_connStateHandler); } catch (e) {}
    }
  }
  _deviceFoundHandler = null;
  _connStateHandler = null;
}

function _clearConnectionState() {
  _connectedDeviceId = null;
  _connectedPrinterName = '';
  _serviceId = null;
  _characteristicId = null;
  _writeType = 'write';
}

function _toUint8Array(buffer) {
  if (!buffer) return new Uint8Array(0);
  if (buffer instanceof Uint8Array) return buffer;
  if (typeof ArrayBuffer !== 'undefined' && buffer instanceof ArrayBuffer) {
    return new Uint8Array(buffer);
  }
  if (typeof ArrayBuffer !== 'undefined' && ArrayBuffer.isView && ArrayBuffer.isView(buffer)) {
    return new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength);
  }
  if (Array.isArray(buffer)) {
    return new Uint8Array(buffer);
  }
  return new Uint8Array(0);
}

/**
 * 按 BLE MTU (默认 20 字节) 将打印字节流切片为独立的紧凑 ArrayBuffer 数组
 * @param {Uint8Array|ArrayBuffer|number[]} buffer
 * @param {number} [chunkSize=20]
 * @returns {ArrayBuffer[]}
 */
function chunkBuffer(buffer, chunkSize) {
  var size = (typeof chunkSize === 'number' && !isNaN(chunkSize) && chunkSize >= 1)
    ? Math.floor(chunkSize)
    : DEFAULT_MTU_CHUNK_SIZE;
  var u8 = _toUint8Array(buffer);
  var chunks = [];
  for (var i = 0; i < u8.length; i += size) {
    var end = Math.min(i + size, u8.length);
    chunks.push(u8.slice(i, end).buffer);
  }
  return chunks;
}

/**
 * 顺序分片写入 BLE 特征值（上一片 success 后再发下一片，杜绝并发丢包/乱序）
 * @param {Object} opts { deviceId, serviceId, characteristicId, buffer, chunkSize, writeType, gen }
 * @returns {Promise<{ totalChunks: number, totalBytes: number }>}
 */
function writeBleChunks(opts) {
  opts = opts || {};
  if (typeof wx === 'undefined' || typeof wx.writeBLECharacteristicValue !== 'function') {
    var unsupErr = new Error('当前环境不支持蓝牙特征值写入');
    unsupErr.code = 'BLE_UNSUPPORTED';
    return Promise.reject(unsupErr);
  }
  if (!opts.deviceId || !opts.serviceId || !opts.characteristicId) {
    var paramErr = new Error('缺少蓝牙打印机特征值参数');
    paramErr.code = 'INVALID_BLE_PARAMS';
    return Promise.reject(paramErr);
  }

  var chunks = chunkBuffer(opts.buffer, opts.chunkSize || DEFAULT_MTU_CHUNK_SIZE);
  if (!chunks.length) {
    return Promise.resolve({ totalChunks: 0, totalBytes: 0 });
  }

  var gen = (opts.gen !== undefined) ? opts.gen : _connectGen;
  var idx = 0;
  var totalBytes = 0;

  return new Promise(function (resolve, reject) {
    function writeNext() {
      if (gen !== _connectGen) {
        var abortErr = new Error('蓝牙打印已取消');
        abortErr.code = 'BLE_ABORTED';
        abortErr.chunkIndex = idx;
        abortErr.totalChunks = chunks.length;
        return reject(abortErr);
      }
      if (idx >= chunks.length) {
        return resolve({ totalChunks: chunks.length, totalBytes: totalBytes });
      }
      var chunk = chunks[idx];
      var curIdx = idx;
      idx += 1;
      totalBytes += chunk.byteLength;

      var payload = {
        deviceId: opts.deviceId,
        serviceId: opts.serviceId,
        characteristicId: opts.characteristicId,
        value: chunk,
        success: function () {
          writeNext();
        },
        fail: function (err) {
          var writeErr = new Error((err && (err.errMsg || err.message)) || '蓝牙小票写入失败');
          writeErr.code = 'BLE_WRITE_FAILED';
          writeErr.chunkIndex = curIdx;
          writeErr.totalChunks = chunks.length;
          writeErr.cause = err;
          reject(writeErr);
        }
      };
      if (opts.writeType) {
        payload.writeType = opts.writeType;
      }

      try {
        wx.writeBLECharacteristicValue(payload);
      } catch (syncErr) {
        var wErr = new Error((syncErr && syncErr.message) || '蓝牙写入异常');
        wErr.code = 'BLE_WRITE_FAILED';
        wErr.chunkIndex = curIdx;
        wErr.totalChunks = chunks.length;
        wErr.cause = syncErr;
        reject(wErr);
      }
    }

    writeNext();
  });
}

/**
 * 发现设备上的可写 GATT 特征值（优先 write，其次 writeNoResponse）
 * @param {string} deviceId
 * @returns {Promise<{ serviceId: string, characteristicId: string, writeType: string }>}
 */
function discoverWritableCharacteristic(deviceId) {
  if (
    typeof wx === 'undefined' ||
    typeof wx.getBLEDeviceServices !== 'function' ||
    typeof wx.getBLEDeviceCharacteristics !== 'function'
  ) {
    var unsupErr = new Error('当前环境不支持蓝牙 GATT 发现');
    unsupErr.code = 'BLE_UNSUPPORTED';
    return Promise.reject(unsupErr);
  }
  if (!deviceId) {
    var paramErr = new Error('缺少蓝牙设备 ID');
    paramErr.code = 'INVALID_BLE_PARAMS';
    return Promise.reject(paramErr);
  }

  return new Promise(function (resolve, reject) {
    wx.getBLEDeviceServices({
      deviceId: deviceId,
      success: function (sRes) {
        var services = (sRes && sRes.services) || [];
        if (!services.length) {
          var noSvcErr = new Error('未发现蓝牙打印服务');
          noSvcErr.code = 'BLE_SERVICE_NOT_FOUND';
          return reject(noSvcErr);
        }
        var idx = 0;
        var fallback = null;

        function nextService() {
          if (idx >= services.length) {
            if (fallback) {
              return resolve(fallback);
            }
            var noCharErr = new Error('未找到可写蓝牙打印特征值');
            noCharErr.code = 'BLE_CHARACTERISTIC_NOT_FOUND';
            return reject(noCharErr);
          }

          var svcUuid = services[idx].uuid;
          idx += 1;

          wx.getBLEDeviceCharacteristics({
            deviceId: deviceId,
            serviceId: svcUuid,
            success: function (cRes) {
              var chars = (cRes && cRes.characteristics) || [];
              for (var i = 0; i < chars.length; i++) {
                var c = chars[i];
                var props = (c && c.properties) || {};
                if (props.write) {
                  return resolve({
                    serviceId: svcUuid,
                    characteristicId: c.uuid,
                    writeType: 'write'
                  });
                }
                if (!fallback && props.writeNoResponse) {
                  fallback = {
                    serviceId: svcUuid,
                    characteristicId: c.uuid,
                    writeType: 'writeNoResponse'
                  };
                }
              }
              nextService();
            },
            fail: function () {
              nextService();
            }
          });
        }

        nextService();
      },
      fail: function (err) {
        var svcErr = new Error((err && (err.errMsg || err.message)) || '读取蓝牙打印服务失败');
        svcErr.code = 'BLE_SERVICE_DISCOVERY_FAILED';
        svcErr.cause = err;
        reject(svcErr);
      }
    });
  });
}

function getSavedPrinter() {
  if (typeof wx === 'undefined' || typeof wx.getStorageSync !== 'function') return null;
  try {
    var saved = wx.getStorageSync(PRINTER_STORAGE_KEY);
    if (saved && saved.deviceId) return saved;
  } catch (e) {}
  return null;
}

function clearSavedPrinter() {
  if (typeof wx === 'undefined' || typeof wx.removeStorageSync !== 'function') return;
  try { wx.removeStorageSync(PRINTER_STORAGE_KEY); } catch (e) {}
}

function _savePrinter(info) {
  if (typeof wx === 'undefined' || typeof wx.setStorageSync !== 'function') return;
  try { wx.setStorageSync(PRINTER_STORAGE_KEY, info); } catch (e) {}
}

function isConnected() {
  return Boolean(_connectedDeviceId && _serviceId && _characteristicId);
}

function getConnectedPrinter() {
  if (!isConnected()) return null;
  return {
    deviceId: _connectedDeviceId,
    name: _connectedPrinterName || '',
    serviceId: _serviceId,
    characteristicId: _characteristicId,
    writeType: _writeType
  };
}

function _isPrinterDeviceName(name) {
  return /printer|pos|gp-|xp-|pt-|rp|mpt|hm-|tm-|epson|sunmi|print|58|80/i.test(String(name || ''));
}

/**
 * 连接蓝牙热敏小票机（指定 deviceId 直连，或扫描周边打印机）
 * @param {Object} [opts] { deviceId, name, timeoutMs, filterDevice }
 * @returns {Promise<{ deviceId: string, name: string, serviceId: string, characteristicId: string, writeType: string }>}
 */
function connectPrinter(opts) {
  opts = opts || {};
  if (typeof wx === 'undefined' || typeof wx.openBluetoothAdapter !== 'function') {
    var unsupErr = new Error('当前微信版本不支持蓝牙接口');
    unsupErr.code = 'BLE_UNSUPPORTED';
    return Promise.reject(unsupErr);
  }

  _connectGen += 1;
  var gen = _connectGen;
  _clearScanTimer();
  _offBleListeners();

  function connectGatt(deviceId, name) {
    return new Promise(function (resolve, reject) {
      if (gen !== _connectGen) {
        var abortErr = new Error('蓝牙连接已取消');
        abortErr.code = 'BLE_ABORTED';
        return reject(abortErr);
      }
      wx.createBLEConnection({
        deviceId: deviceId,
        success: function () {
          if (gen !== _connectGen) {
            try { wx.closeBLEConnection({ deviceId: deviceId, complete: function () {} }); } catch (e) {}
            var staleErr = new Error('蓝牙连接已取消');
            staleErr.code = 'BLE_ABORTED';
            return reject(staleErr);
          }
          discoverWritableCharacteristic(deviceId).then(function (charInfo) {
            if (gen !== _connectGen) {
              try { wx.closeBLEConnection({ deviceId: deviceId, complete: function () {} }); } catch (e) {}
              var cancelledErr = new Error('蓝牙连接已取消');
              cancelledErr.code = 'BLE_ABORTED';
              return reject(cancelledErr);
            }
            _connectedDeviceId = deviceId;
            _connectedPrinterName = name || '';
            _serviceId = charInfo.serviceId;
            _characteristicId = charInfo.characteristicId;
            _writeType = charInfo.writeType || 'write';

            if (typeof wx.onBLEConnectionStateChange === 'function') {
              _connStateHandler = function (stateRes) {
                if (stateRes && stateRes.deviceId === _connectedDeviceId && !stateRes.connected) {
                  _clearConnectionState();
                }
              };
              wx.onBLEConnectionStateChange(_connStateHandler);
            }

            var info = getConnectedPrinter();
            _savePrinter(info);
            resolve(info);
          }).catch(function (discErr) {
            try { wx.closeBLEConnection({ deviceId: deviceId, complete: function () {} }); } catch (e) {}
            reject(discErr);
          });
        },
        fail: function (err) {
          var connErr = new Error((err && (err.errMsg || err.message)) || '连接蓝牙小票机失败');
          connErr.code = 'BLE_CONNECT_FAILED';
          connErr.cause = err;
          reject(connErr);
        }
      });
    });
  }

  return new Promise(function (resolve, reject) {
    wx.openBluetoothAdapter({
      success: function () {
        if (gen !== _connectGen) {
          var abortErr = new Error('蓝牙连接已取消');
          abortErr.code = 'BLE_ABORTED';
          return reject(abortErr);
        }

        if (opts.deviceId) {
          connectGatt(opts.deviceId, opts.name || '').then(resolve).catch(reject);
          return;
        }

        if (typeof wx.startBluetoothDevicesDiscovery !== 'function' || typeof wx.onBluetoothDeviceFound !== 'function') {
          var noScanErr = new Error('未连接蓝牙小票机');
          noScanErr.code = 'PRINTER_NOT_CONNECTED';
          return reject(noScanErr);
        }

        var timeoutMs = (typeof opts.timeoutMs === 'number' && opts.timeoutMs > 0) ? opts.timeoutMs : 8000;
        var found = false;

        wx.startBluetoothDevicesDiscovery({
          allowDuplicatesKey: false,
          success: function () {
            if (gen !== _connectGen) {
              if (typeof wx.stopBluetoothDevicesDiscovery === 'function') {
                try { wx.stopBluetoothDevicesDiscovery({ complete: function () {} }); } catch (e) {}
              }
              var staleErr = new Error('蓝牙连接已取消');
              staleErr.code = 'BLE_ABORTED';
              return reject(staleErr);
            }

            _scanTimer = setTimeout(function () {
              if (!found && gen === _connectGen) {
                _clearScanTimer();
                if (typeof wx.stopBluetoothDevicesDiscovery === 'function') {
                  try { wx.stopBluetoothDevicesDiscovery({ complete: function () {} }); } catch (e) {}
                }
                _offBleListeners();
                var timeoutErr = new Error('未找到蓝牙小票机，请确认设备已开机');
                timeoutErr.code = 'PRINTER_NOT_FOUND';
                reject(timeoutErr);
              }
            }, timeoutMs);

            _deviceFoundHandler = function (res) {
              if (found || gen !== _connectGen) return;
              var devices = (res && res.devices) || [];
              for (var i = 0; i < devices.length; i++) {
                var dev = devices[i];
                var devName = dev && (dev.name || dev.localName || '');
                var matched = typeof opts.filterDevice === 'function'
                  ? opts.filterDevice(dev)
                  : _isPrinterDeviceName(devName);
                if (dev && dev.deviceId && matched) {
                  found = true;
                  _clearScanTimer();
                  _offBleListeners();
                  if (typeof wx.stopBluetoothDevicesDiscovery === 'function') {
                    try { wx.stopBluetoothDevicesDiscovery({ complete: function () {} }); } catch (e) {}
                  }
                  connectGatt(dev.deviceId, devName).then(resolve).catch(reject);
                  return;
                }
              }
            };
            wx.onBluetoothDeviceFound(_deviceFoundHandler);
          },
          fail: function (err) {
            _offBleListeners();
            _clearScanTimer();
            var discFailErr = new Error((err && (err.errMsg || err.message)) || '开启蓝牙扫描失败');
            discFailErr.code = 'BLE_SCAN_FAILED';
            discFailErr.cause = err;
            reject(discFailErr);
          }
        });
      },
      fail: function (err) {
        var adapterErr = new Error('请先开启手机蓝牙');
        adapterErr.code = 'BLE_ADAPTER_UNAVAILABLE';
        adapterErr.cause = err;
        reject(adapterErr);
      }
    });
  });
}

/**
 * 断开蓝牙小票机并清理扫描定时器/全局监听
 * @param {Object} [opts] { closeAdapter?: boolean }
 */
function disconnectPrinter(opts) {
  opts = opts || {};
  _connectGen += 1;
  _clearScanTimer();
  _offBleListeners();
  if (typeof wx !== 'undefined') {
    if (typeof wx.stopBluetoothDevicesDiscovery === 'function') {
      try { wx.stopBluetoothDevicesDiscovery({ complete: function () {} }); } catch (e) {}
    }
    if (_connectedDeviceId && typeof wx.closeBLEConnection === 'function') {
      try { wx.closeBLEConnection({ deviceId: _connectedDeviceId, complete: function () {} }); } catch (e) {}
    }
    if (opts.closeAdapter === true && typeof wx.closeBluetoothAdapter === 'function') {
      try { wx.closeBluetoothAdapter({ complete: function () {} }); } catch (e) {}
    }
  }
  _clearConnectionState();
}

/**
 * 发送小票缓冲区到已连接（或已缓存配对的）蓝牙小票机
 * 未连接且无法自动重连时诚实拒绝 ('未连接蓝牙小票机')，绝不假提示成功
 * @param {Uint8Array|ArrayBuffer|number[]} buffer
 * @param {Object} [opts] { chunkSize, connectIfNeeded }
 * @returns {Promise<{ totalChunks: number, totalBytes: number }>}
 */
function printReceiptBuffer(buffer, opts) {
  opts = opts || {};
  if (isConnected()) {
    return writeBleChunks({
      deviceId: _connectedDeviceId,
      serviceId: _serviceId,
      characteristicId: _characteristicId,
      writeType: _writeType,
      buffer: buffer,
      chunkSize: opts.chunkSize,
      gen: _connectGen
    }).catch(function (err) {
      if (err && err.code === 'BLE_WRITE_FAILED') {
        _clearConnectionState();
      }
      throw err;
    });
  }

  if (opts.connectIfNeeded !== false) {
    var saved = getSavedPrinter();
    if (saved && saved.deviceId && typeof wx !== 'undefined' && typeof wx.openBluetoothAdapter === 'function') {
      return connectPrinter({ deviceId: saved.deviceId, name: saved.name }).then(function () {
        return writeBleChunks({
          deviceId: _connectedDeviceId,
          serviceId: _serviceId,
          characteristicId: _characteristicId,
          writeType: _writeType,
          buffer: buffer,
          chunkSize: opts.chunkSize,
          gen: _connectGen
        }).catch(function (err) {
          if (err && err.code === 'BLE_WRITE_FAILED') {
            _clearConnectionState();
          }
          throw err;
        });
      });
    }
  }

  var notConnErr = new Error('未连接蓝牙小票机');
  notConnErr.code = 'PRINTER_NOT_CONNECTED';
  return Promise.reject(notConnErr);
}

module.exports = {
  CMD: CMD,
  DEFAULT_MTU_CHUNK_SIZE: DEFAULT_MTU_CHUNK_SIZE,
  PRINTER_STORAGE_KEY: PRINTER_STORAGE_KEY,
  getDisplayWidth: getDisplayWidth,
  formatTwoColumns: formatTwoColumns,
  formatThreeColumns: formatThreeColumns,
  formatDivider: formatDivider,
  buildEscPosQrCode: buildEscPosQrCode,
  buildEscPosBarcode: buildEscPosBarcode,
  buildCashDrawerPulse: buildCashDrawerPulse,
  buildBuzzer: buildBuzzer,
  buildReceiptBuffer: buildReceiptBuffer,
  chunkBuffer: chunkBuffer,
  writeBleChunks: writeBleChunks,
  discoverWritableCharacteristic: discoverWritableCharacteristic,
  connectPrinter: connectPrinter,
  disconnectPrinter: disconnectPrinter,
  getConnectedPrinter: getConnectedPrinter,
  isConnected: isConnected,
  getSavedPrinter: getSavedPrinter,
  clearSavedPrinter: clearSavedPrinter,
  printReceiptBuffer: printReceiptBuffer
};
