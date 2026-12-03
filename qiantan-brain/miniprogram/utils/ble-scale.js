/**
 * 微信小程序蓝牙计价秤驱动模块 — utils/ble-scale.js
 *
 * 支持市面主流商用蓝牙电子计价秤（凯丰、友声、大华等支持 BLE 称重广播的秤体）。
 * 重量数据实时解析并通过 onWeight(weightInJin) 回调输出（单位统一换算为「斤」）。
 *
 * 修复 BUG-005：全局监听（onBluetoothDeviceFound / onBLECharacteristicValueChange）此前每次
 * connect 都叠加注册且从不注销，导致重连/退页再进后历史回调叠加触发、购物车数量错乱、toast 刷屏。
 * 现缓存监听句柄，connect 前先 off 旧监听，disconnect 统一注销监听 + 停扫描 + 关适配器 + 清定时器。
 */

var _connectedDeviceId = null;
var _serviceId = null;
var _characteristicId = null;
var _isConnecting = false;
var _connectGen = 0;

// 全局监听句柄缓存：用于 reconnect 前 off 旧监听，避免重复叠加回调
var _deviceFoundHandler = null;
var _valueChangeHandler = null;
// 8 秒扫描超时定时器句柄（模块级，便于 disconnect 时清理）
var _scanTimer = null;

/**
 * 品牌协议枚举
 */
var ScaleBrand = {
  AUTO: 'AUTO',
  KAIFENG: 'KAIFENG',
  DAHUA: 'DAHUA',
  DIGI: 'DIGI',
  TOLEDO: 'TOLEDO',
  GENERIC: 'GENERIC'
};

/**
 * 将各种秤端重量单位统一换算为「斤」（1 斤 = 0.5 kg = 500 g）
 * @param {number} value 原始数值
 * @param {string} [unit] 单位 ('kg' | 'g' | 'jin' | 'lb' | 'oz')
 * @returns {number} 斤数
 */
function convertWeightToJin(value, unit) {
  var u = (unit || 'kg').toLowerCase();
  if (u === 'kg') return value * 2;
  if (u === 'g') return value / 500;
  if (u === 'lb') return value * 0.90718474;
  if (u === 'oz') return value * 0.05669904625;
  return value; // 'jin'
}

/**
 * 深度解析秤端广播/特征值中的重量数据包
 * 支持寺冈 DIGI、大华 DAHUA、托利多 METTLER TOLEDO、凯丰 KAIFENG 及通用 ASCII/二进制协议
 * @param {ArrayBuffer|Uint8Array} buffer 原始二进制或字节流
 * @param {string} [brandHint] 指定品牌（可选：'KAIFENG'|'DAHUA'|'DIGI'|'TOLEDO'|'GENERIC'|'AUTO'）
 * @returns {Object|null} 解析结果包
 */
function parseScalePacket(buffer, brandHint) {
  if (!buffer || !buffer.byteLength) return null;
  try {
    var u8 = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    if (!u8.length) return null;

    var isPrintableAscii = true;
    var str = '';
    for (var i = 0; i < u8.length; i++) {
      var b = u8[i];
      if (b < 0x20 && b !== 0x0A && b !== 0x0D && b !== 0x09 && b !== 0x02 && b !== 0x03) {
        isPrintableAscii = false;
      }
      str += String.fromCharCode(b);
    }

    var brand = (brandHint || 'AUTO').toUpperCase();

    // 1. 托利多 METTLER TOLEDO (MT-SICS 协议或托利多连续协议)
    if (brand === 'TOLEDO' || brand === 'AUTO') {
      // 模式 A: MT-SICS 格式 "S S     1.250 kg\r\n" 或 "S D     0.500 kg\r\n"
      var sicsMatch = str.match(/S\s+([SDI])\s+([+-]?\s*\d+(?:\.\d+)?)\s*([a-zA-Z]+)?/);
      if (sicsMatch) {
        var statusFlag = sicsMatch[1];
        if (statusFlag === 'I') return null;
        var sicsVal = parseFloat(sicsMatch[2].replace(/\s+/g, ''));
        if (isNaN(sicsVal) || sicsVal < 0) return null;
        if (sicsVal === 0) sicsVal = 0;
        var sicsUnit = (sicsMatch[3] || 'kg').toLowerCase();
        var sicsJin = convertWeightToJin(sicsVal, sicsUnit);
        if (sicsJin === 0) sicsJin = 0;
        return {
          success: true,
          weightJin: sicsJin.toFixed(2),
          weightKg: (sicsJin / 2).toFixed(3),
          isStable: statusFlag === 'S',
          isZero: Math.abs(sicsVal) < 0.0001,
          isTare: false,
          tareJin: '0.00',
          brand: 'TOLEDO',
          protocol: 'MT_SICS',
          rawUnit: sicsUnit
        };
      }
      // 模式 B: 托利多连续输出格式 0x02 + Status A/B/C + 6字节净重 + 6字节皮重
      if (u8[0] === 0x02 && u8.length >= 16) {
        var statusB = u8[2];
        var netAscii = str.substr(4, 6).trim();
        var netNum = parseFloat(netAscii);
        if (!isNaN(netNum) && netNum >= 0) {
          if (netNum === 0) netNum = 0;
          var isStableToledo = (statusB & 0x01) === 0; // bit 0: 0=stable
          var isNet = (statusB & 0x02) !== 0;
          return {
            success: true,
            weightJin: (netNum * 2).toFixed(2),
            weightKg: netNum.toFixed(3),
            isStable: isStableToledo,
            isZero: (statusB & 0x04) !== 0,
            isTare: isNet,
            tareJin: '0.00',
            brand: 'TOLEDO',
            protocol: 'TOLEDO_CONTINUOUS',
            rawUnit: 'kg'
          };
        }
      }
      if (brand === 'TOLEDO') return null;
    }

    // 2. 寺冈 DIGI (SM 系列 / DS 系列)
    if (brand === 'DIGI' || brand === 'AUTO') {
      // 寺冈 SM-100 / DS 标准格式: 0x02 + '0'/'1' + Status + 6 ASCII 净重 + ... + 0x03
      if (u8[0] === 0x02 && (u8[1] === 0x30 || u8[1] === 0x31) && u8.length >= 10) {
        var digiStatus = u8[2];
        var digiWeightStr = str.substr(3, 6);
        var digiVal = parseFloat(digiWeightStr);
        if (!isNaN(digiVal)) {
          var actualKg = digiVal >= 100 ? digiVal / 1000 : digiVal;
          var actualJin = actualKg * 2;
          return {
            success: true,
            weightJin: actualJin.toFixed(2),
            weightKg: actualKg.toFixed(3),
            isStable: (digiStatus & 0x01) !== 0,
            isZero: (digiStatus & 0x02) !== 0,
            isTare: (digiStatus & 0x04) !== 0,
            tareJin: '0.00',
            brand: 'DIGI',
            protocol: 'DIGI_SM',
            rawUnit: 'kg'
          };
        }
      }
      if (brand === 'DIGI') return null;
    }

    // 3. 大华 DAHUA (TM 系列 / 条码计价秤)
    if (brand === 'DAHUA' || brand === 'AUTO') {
      // 大华通讯协议: STX (0x02) + 状态('S'/'U') + 净重('N'/'G') + 6位定点净重(3位隐含小数)或带小数重量 + 单位('kg'/'jin'/'g') + ETX (0x03)
      var dahuaMatch = str.match(/\x02([SUO])([NG])\s*(\d{6}|\d{1,6}\.\d+)\s*(kg|jin|g)?\x03/i);
      if (dahuaMatch) {
        var dhStatus = dahuaMatch[1];
        var dhTare = dahuaMatch[2];
        var dhNumStr = dahuaMatch[3];
        var dhRawWeight = dhNumStr.indexOf('.') >= 0 ? parseFloat(dhNumStr) : (parseFloat(dhNumStr) / 1000);
        var dhUnit = (dahuaMatch[4] || 'kg').toLowerCase();
        var dhJin = convertWeightToJin(dhRawWeight, dhUnit);
        if (dhJin === 0) dhJin = 0;
        return {
          success: true,
          weightJin: dhJin.toFixed(2),
          weightKg: (dhJin / 2).toFixed(3),
          isStable: dhStatus.toUpperCase() === 'S',
          isZero: dhRawWeight === 0,
          isTare: dhTare.toUpperCase() === 'N',
          tareJin: '0.00',
          brand: 'DAHUA',
          protocol: 'DAHUA_TM',
          rawUnit: dhUnit
        };
      }
      if (brand === 'DAHUA') return null;
    }

    // 4. 凯丰 KAIFENG (凯丰专用商用 BLE 广播包 / 数据包)
    if (brand === 'KAIFENG' || brand === 'AUTO') {
      // 凯丰 0xAA 0x55 或 0xFA 0xFB 格式 (12-14 字节)
      if ((u8[0] === 0xAA && u8[1] === 0x55) || (u8[0] === 0xFA && u8[1] === 0xFB)) {
        if (u8.length >= 7) {
          var kfStatus = u8[2];
          var isStableKf = (kfStatus & 0x01) === 0x01;
          var isZeroKf = (kfStatus & 0x02) === 0x02;
          var isTareKf = (kfStatus & 0x04) === 0x04;
          var isKg = (kfStatus & 0x10) === 0; // bit 4: 0=kg, 1=斤
          var rawInt = (u8[3] << 8) | u8[4];
          var kfJin = isKg ? (rawInt / 1000) * 2 : rawInt / 100;
          return {
            success: true,
            weightJin: kfJin.toFixed(2),
            weightKg: (kfJin / 2).toFixed(3),
            isStable: isStableKf,
            isZero: isZeroKf,
            isTare: isTareKf,
            tareJin: '0.00',
            brand: 'KAIFENG',
            protocol: 'KAIFENG_BLE_ADV',
            rawUnit: isKg ? 'kg' : 'jin'
          };
        }
      }
      if (brand === 'KAIFENG') return null;
    }

    // 5. 通用 ASCII 格式 (例如 "ST,GS,+01.250kg" 或 "ST,GS,+  500.0g" 或 "WN: 03.45")
    var match = str.match(/([+-]?\s*\d+(?:\.\d+)?)\s*(kg|jin|lb|oz|g)?(?![a-z])/i);
    if (match) {
      var val = parseFloat(match[1].replace(/\s+/g, ''));
      if (isNaN(val) || val < 0) {
        return null;
      }
      if (val === 0) val = 0;
      var unit = (match[2] || (str.toLowerCase().indexOf('kg') >= 0 ? 'kg' : 'jin')).toLowerCase();
      var jinVal = convertWeightToJin(val, unit);
      if (jinVal === 0) jinVal = 0;
      var valJin = jinVal.toFixed(2);
      var upperStr = str.toUpperCase();
      var isStableGen = upperStr.indexOf('US') < 0 && upperStr.indexOf('UNSTABLE') < 0 && upperStr.indexOf('DYNAMIC') < 0;
      var isTareGen = upperStr.indexOf('NT') >= 0 || upperStr.indexOf('NET') >= 0;
      return {
        success: true,
        weightJin: valJin,
        weightKg: (jinVal / 2).toFixed(3),
        isStable: isStableGen,
        isZero: val === 0,
        isTare: isTareGen,
        tareJin: '0.00',
        brand: 'GENERIC',
        protocol: 'ASCII_GENERIC',
        rawUnit: unit
      };
    }

    if (isPrintableAscii) {
      return null;
    }

    // 6. 经典二进制重量 (2字节整型，分度值 0.01 斤)
    if (u8.length >= 4) {
      var rawBin = (u8[1] << 8) | u8[2];
      var jinBin = (rawBin / 100).toFixed(2);
      return {
        success: true,
        weightJin: jinBin,
        weightKg: (parseFloat(jinBin) / 2).toFixed(3),
        isStable: true,
        isZero: rawBin === 0,
        isTare: false,
        tareJin: '0.00',
        brand: 'GENERIC',
        protocol: 'BINARY_CLASSIC',
        rawUnit: 'jin'
      };
    }
  } catch (e) {
    console.warn('[BLE Scale] 数据解析失败:', e);
  }
  return null;
}

/** 解析秤端广播/特征值中的重量数据（向后兼容，返回斤数字符串） */
function parseScaleData(buffer, brandHint) {
  var packet = parseScalePacket(buffer, brandHint);
  return packet ? packet.weightJin : null;
}

function _clearScanTimer() {
  if (_scanTimer) {
    clearTimeout(_scanTimer);
    _scanTimer = null;
  }
}

function _offListeners() {
  if (_deviceFoundHandler && typeof wx.offBluetoothDeviceFound === 'function') {
    wx.offBluetoothDeviceFound(_deviceFoundHandler);
  }
  if (_valueChangeHandler && typeof wx.offBLECharacteristicValueChange === 'function') {
    wx.offBLECharacteristicValueChange(_valueChangeHandler);
  }
  _deviceFoundHandler = null;
  _valueChangeHandler = null;
}

function connect(options) {
  options = options || {};
  var onWeight = options.onWeight || function () {};
  var onPacket = options.onPacket || null;
  var onConnected = options.onConnected || function () {};
  var onError = options.onError || function () {};
  var brandHint = options.brand || ScaleBrand.AUTO;

  if (_isConnecting) return;
  _isConnecting = true;
  _connectGen += 1;
  var gen = _connectGen;

  // 若已有历史连接先断开，避免遗留旧连接占用 GATT 通道
  if (_connectedDeviceId && typeof wx.closeBLEConnection === 'function') {
    try { wx.closeBLEConnection({ deviceId: _connectedDeviceId, complete: function () {} }); } catch (e) {}
    _connectedDeviceId = null;
  }

  // 清理上一次可能残留的全局监听与定时器，防止重复注册叠加
  _offListeners();
  _clearScanTimer();

  if (typeof wx.openBluetoothAdapter !== 'function') {
    _isConnecting = false;
    onError('当前微信版本不支持蓝牙接口');
    return;
  }

  wx.openBluetoothAdapter({
    success: function () {
      if (gen !== _connectGen) { _isConnecting = false; return; }
      wx.startBluetoothDevicesDiscovery({
        allowDuplicatesKey: false,
        success: function () {
          if (gen !== _connectGen) { _isConnecting = false; return; }
          var found = false;

          _scanTimer = setTimeout(function () {
            if (!found && gen === _connectGen) {
              wx.stopBluetoothDevicesDiscovery({ complete: function () {} });
              _offListeners();
              _clearScanTimer();
              _isConnecting = false;
              onError('未搜寻到兼容的蓝牙电子秤，请确保秤已开机');
            }
          }, 8000);

          _deviceFoundHandler = function (res) {
            if (gen !== _connectGen) return;
            (res.devices || []).forEach(function (device) {
              var name = (device.name || device.localName || '').toLowerCase();
              // 匹配商用电子秤常见蓝牙名特征 (支持凯丰、大华、寺冈、托利多、友声等)
              if (name && (name.indexOf('scale') >= 0 || name.indexOf('weight') >= 0 || name.indexOf('electronic') >= 0 || name.indexOf('kf') >= 0 || name.indexOf('kaifeng') >= 0 || name.indexOf('dahua') >= 0 || name.indexOf('dh-') >= 0 || name.indexOf('digi') >= 0 || name.indexOf('toledo') >= 0 || name.indexOf('mettler') >= 0 || name.indexOf('yousheng') >= 0)) {
                if (found) return;
                found = true;
                _clearScanTimer();
                wx.stopBluetoothDevicesDiscovery({ complete: function () {} });
                _connectDevice(device.deviceId, onWeight, onConnected, onError, onPacket, brandHint, gen);
              }
            });
          };
          wx.onBluetoothDeviceFound(_deviceFoundHandler);
        },
        fail: function () {
          _offListeners();
          _clearScanTimer();
          _isConnecting = false;
          onError('开启蓝牙扫描失败，请检查手机系统权限');
        }
      });
    },
    fail: function () {
      _isConnecting = false;
      onError('请先开启手机蓝牙');
    }
  });
}

function _connectDevice(deviceId, onWeight, onConnected, onError, onPacket, brandHint, gen) {
  wx.createBLEConnection({
    deviceId: deviceId,
    success: function () {
      if (gen !== _connectGen) {
        try { wx.closeBLEConnection({ deviceId: deviceId, complete: function () {} }); } catch (e) {}
        _isConnecting = false;
        return;
      }
      _connectedDeviceId = deviceId;

      // 遍历全部 GATT 服务，优先找带 notify/indicate 特征值的称重服务（避免命中 Generic Access 0x1800）
      wx.getBLEDeviceServices({
        deviceId: deviceId,
        success: function (res) {
          if (gen !== _connectGen) { _isConnecting = false; return; }
          var services = res.services || [];
          if (!services.length) {
            _isConnecting = false;
            onError('未发现电子秤数据服务');
            return;
          }
          var idx = 0;
          var tryNextService = function () {
            if (gen !== _connectGen) { _isConnecting = false; return; }
            if (idx >= services.length) {
              _isConnecting = false;
              onError('电子秤未暴露可读称重特征值');
              return;
            }
            var sId = services[idx].uuid;
            idx += 1;
            wx.getBLEDeviceCharacteristics({
              deviceId: deviceId,
              serviceId: sId,
              success: function (cRes) {
                if (gen !== _connectGen) { _isConnecting = false; return; }
                var chars = cRes.characteristics || [];
                var notifyChar = chars.find(function (c) { return c.properties && (c.properties.notify || c.properties.indicate); });
                if (!notifyChar) {
                  tryNextService();
                  return;
                }
                _serviceId = sId;
                _characteristicId = notifyChar.uuid;
                wx.notifyBLECharacteristicValueChange({
                  deviceId: deviceId,
                  serviceId: sId,
                  characteristicId: notifyChar.uuid,
                  state: true,
                  success: function () {
                    if (gen !== _connectGen) { _isConnecting = false; return; }
                    _isConnecting = false;
                    _valueChangeHandler = function (valRes) {
                      if (gen !== _connectGen) return;
                      var packet = parseScalePacket(valRes.value, brandHint);
                      if (packet && packet.weightJin !== null) {
                        onWeight(packet.weightJin);
                        if (typeof onPacket === 'function') {
                          onPacket(packet);
                        }
                      }
                    };
                    wx.onBLECharacteristicValueChange(_valueChangeHandler);
                    onConnected();
                  },
                  fail: function () {
                    _isConnecting = false;
                    onError('订阅电子秤称重数据失败，请重试');
                  }
                });
              },
              fail: function () {
                tryNextService();
              }
            });
          };
          tryNextService();
        },
        fail: function () {
          _isConnecting = false;
          onError('读取电子秤服务失败，请重试');
        }
      });
    },
    fail: function () {
      _isConnecting = false;
      onError('连接电子秤失败，请重试');
    }
  });
}

function disconnect() {
  _connectGen += 1;
  // 注销全局监听，避免历史回调叠加触发
  _offListeners();
  _clearScanTimer();
  if (typeof wx.stopBluetoothDevicesDiscovery === 'function') {
    wx.stopBluetoothDevicesDiscovery({ complete: function () {} });
  }
  if (_connectedDeviceId) {
    try {
      wx.closeBLEConnection({ deviceId: _connectedDeviceId, complete: function () {} });
    } catch (e) {}
    _connectedDeviceId = null;
  }
  // 关闭适配器释放系统蓝牙资源（由页面 onUnload/onHide 触发，避免长期占用）
  if (typeof wx.closeBluetoothAdapter === 'function') {
    wx.closeBluetoothAdapter({ complete: function () {} });
  }
  _isConnecting = false;
}

module.exports = {
  connect: connect,
  disconnect: disconnect,
  parseScaleData: parseScaleData,
  parseScalePacket: parseScalePacket,
  convertWeightToJin: convertWeightToJin,
  ScaleBrand: ScaleBrand
};
