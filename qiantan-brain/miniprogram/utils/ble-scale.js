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

// 全局监听句柄缓存：用于 reconnect 前 off 旧监听，避免重复叠加回调
var _deviceFoundHandler = null;
var _valueChangeHandler = null;
// 8 秒扫描超时定时器句柄（模块级，便于 disconnect 时清理）
var _scanTimer = null;

/** 解析秤端广播/特征值中的重量数据（兼容 ASCII 与十六进制秤协议） */
function parseScaleData(buffer) {
  if (!buffer || !buffer.byteLength) return null;
  try {
    var u8 = new Uint8Array(buffer);
    var str = '';
    for (var i = 0; i < u8.length; i++) {
      str += String.fromCharCode(u8[i]);
    }
    // 1. ASCII 格式匹配 (例如 "ST,GS,+01.250kg" 或 "1.250" 或 "W: 1.25kg")
    var match = str.match(/([+-]?\d+(?:\.\d+)?)/);
    if (match) {
      var val = parseFloat(match[1]);
      if (!isNaN(val) && val >= 0) {
        // 如果标了 kg，换算为斤 (1kg = 2斤)
        if (str.toLowerCase().indexOf('kg') >= 0) {
          return (val * 2).toFixed(2);
        }
        return val.toFixed(2);
      }
    }
    // 2. 经典二进制重量 (2字节整型，分度值 0.01 或 0.001)
    if (u8.length >= 4) {
      var raw = (u8[1] << 8) | u8[2];
      var jin = (raw / 100).toFixed(2);
      return jin;
    }
  } catch (e) {
    console.warn('[BLE Scale] 数据解析失败:', e);
  }
  return null;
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
  var onConnected = options.onConnected || function () {};
  var onError = options.onError || function () {};

  if (_isConnecting) return;
  _isConnecting = true;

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
      wx.startBluetoothDevicesDiscovery({
        allowDuplicatesKey: false,
        success: function () {
          var found = false;

          _scanTimer = setTimeout(function () {
            if (!found) {
              wx.stopBluetoothDevicesDiscovery({ complete: function () {} });
              _offListeners();
              _clearScanTimer();
              _isConnecting = false;
              onError('未搜寻到兼容的蓝牙电子秤，请确保秤已开机');
            }
          }, 8000);

          _deviceFoundHandler = function (res) {
            (res.devices || []).forEach(function (device) {
              var name = (device.name || device.localName || '').toLowerCase();
              // 匹配商用电子秤常见蓝牙名特征
              if (name && (name.indexOf('scale') >= 0 || name.indexOf('weight') >= 0 || name.indexOf('electronic') >= 0 || name.indexOf('kf') >= 0 || name.indexOf('kaifeng') >= 0)) {
                if (found) return;
                found = true;
                _clearScanTimer();
                wx.stopBluetoothDevicesDiscovery({ complete: function () {} });
                _connectDevice(device.deviceId, onWeight, onConnected, onError);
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

function _connectDevice(deviceId, onWeight, onConnected, onError) {
  wx.createBLEConnection({
    deviceId: deviceId,
    success: function () {
      _connectedDeviceId = deviceId;
      _isConnecting = false;
      onConnected();

      // 获取服务与特征值
      wx.getBLEDeviceServices({
        deviceId: deviceId,
        success: function (res) {
          var services = res.services || [];
          if (!services.length) return;
          var sId = services[0].uuid;
          _serviceId = sId;
          wx.getBLEDeviceCharacteristics({
            deviceId: deviceId,
            serviceId: sId,
            success: function (cRes) {
              var chars = cRes.characteristics || [];
              var notifyChar = chars.find(function (c) { return c.properties.notify || c.properties.indicate; }) || chars[0];
              if (notifyChar) {
                _characteristicId = notifyChar.uuid;
                wx.notifyBLECharacteristicValueChange({
                  deviceId: deviceId,
                  serviceId: sId,
                  characteristicId: notifyChar.uuid,
                  state: true,
                  success: function () {
                    _valueChangeHandler = function (valRes) {
                      var weight = parseScaleData(valRes.value);
                      if (weight !== null) {
                        onWeight(weight);
                      }
                    };
                    wx.onBLECharacteristicValueChange(_valueChangeHandler);
                  }
                });
              }
            }
          });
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
  disconnect: disconnect
};
