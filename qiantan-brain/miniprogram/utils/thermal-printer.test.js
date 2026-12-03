var test = require('node:test');
var assert = require('node:assert');
var printer = require('./thermal-printer');

test('thermal-printer · display width calculation', function (t) {
  assert.strictEqual(printer.getDisplayWidth('abc'), 3);
  assert.strictEqual(printer.getDisplayWidth('苹果'), 4);
  assert.strictEqual(printer.getDisplayWidth('番茄2.5斤'), 9);
  assert.strictEqual(printer.getDisplayWidth(''), 0);
});

test('thermal-printer · column formatting and alignment', function (t) {
  // 58mm (32 列)
  var line58 = printer.formatTwoColumns('应收:', '¥25.00', 32);
  assert.strictEqual(printer.getDisplayWidth(line58), 32);
  assert.ok(line58.startsWith('应收:'));
  assert.ok(line58.endsWith('¥25.00'));

  // 80mm (48 列)
  var line80 = printer.formatTwoColumns('实付金额:', '¥100.00', 48);
  assert.strictEqual(printer.getDisplayWidth(line80), 48);

  // 三列排版
  var threeCol = printer.formatThreeColumns('本地黄瓜', '3.00x2', '6.00', 32);
  assert.strictEqual(printer.getDisplayWidth(threeCol), 32);

  // 分隔线
  var divider = printer.formatDivider('-', 32);
  assert.strictEqual(divider.length, 32);
  assert.strictEqual(divider, '--------------------------------');
});

test('thermal-printer · QR code and ESC/POS byte sequence generation', function (t) {
  var qrBytes = printer.buildEscPosQrCode('https://qiantan.app/t/123');
  assert.ok(Array.isArray(qrBytes));
  assert.ok(qrBytes.length > 20);
  // 包含 Model 2 与打印指令
  assert.strictEqual(qrBytes[0], 0x1D);
  assert.strictEqual(qrBytes[1], 0x28);
  assert.strictEqual(qrBytes[2], 0x6B);
});

test('thermal-printer · full receipt buffer builder', function (t) {
  var mockReceipt = {
    stallName: '千摊生鲜老张摊位',
    subTitle: '晨光新鲜保障 · 产地直达',
    orderNo: 'QT-20261116-88',
    time: '2026-11-16 08:30',
    operator: '老张',
    items: [
      { name: '水灵菠菜', spec: '早市特选', price: 4.5, quantity: '2斤', total: 9.0 },
      { name: '红富士苹果', spec: '', price: 6.0, quantity: '3斤', total: 18.0 }
    ],
    totalAmount: 27.0,
    discountAmount: 2.0,
    paidAmount: 25.0,
    payMethod: '微信支付',
    traceCode: 'TRACE-20261116-SH-9921',
    qrText: 'https://qiantan.app/trace/9921'
  };

  var buffer58 = printer.buildReceiptBuffer(mockReceipt, { paperWidth: 58 });
  assert.ok(buffer58 instanceof Uint8Array);
  assert.ok(buffer58.length > 100);

  // 80mm
  var buffer80 = printer.buildReceiptBuffer(mockReceipt, { paperWidth: 80, qrCode: true });
  assert.ok(buffer80 instanceof Uint8Array);
  assert.ok(buffer80.length > buffer58.length - 20);

  // 验证开头重置指令 ESC @ (0x1B, 0x40)
  assert.strictEqual(buffer58[0], 0x1B);
  assert.strictEqual(buffer58[1], 0x40);

  // 验证结尾切刀指令 GS V 1 (0x1D, 0x56, 0x01)
  var len = buffer58.length;
  assert.strictEqual(buffer58[len - 3], 0x1D);
  assert.strictEqual(buffer58[len - 2], 0x56);
  assert.strictEqual(buffer58[len - 1], 0x01);
});

test('thermal-printer · barcode CODE128, drawer pulse, and buzzer', function (t) {
  // Barcode CODE128
  var barcodeBytes = printer.buildEscPosBarcode('QT2026111801', { height: 60, width: 2 });
  assert.ok(Array.isArray(barcodeBytes));
  // GS h, GS w, GS H, GS k
  assert.strictEqual(barcodeBytes[0], 0x1D);
  assert.strictEqual(barcodeBytes[1], 0x68);
  assert.strictEqual(barcodeBytes[2], 60);

  // Cash drawer pulse
  var pulse0 = printer.buildCashDrawerPulse(0);
  assert.deepStrictEqual(pulse0, [0x1B, 0x70, 0x00, 0x19, 0xFA]);
  var pulse1 = printer.buildCashDrawerPulse(1);
  assert.deepStrictEqual(pulse1, [0x1B, 0x70, 0x01, 0x19, 0xFA]);

  // Buzzer
  var beep = printer.buildBuzzer(2, 3);
  assert.deepStrictEqual(beep, [0x1B, 0x42, 0x02, 0x03]);

  // Receipt with drawer and barcode
  var receipt = {
    stallName: '鲜·晨光菜市',
    barcode: '690123456789',
    totalAmount: 15.0
  };
  var buf = printer.buildReceiptBuffer(receipt, { openDrawer: true, beep: true });
  assert.ok(buf instanceof Uint8Array);
  assert.ok(buf.length > 50);
});

test('MP-002: chunkBuffer splits buffers into tight <=20-byte ArrayBuffer slices', function () {
  assert.deepStrictEqual(printer.chunkBuffer(null), []);
  assert.deepStrictEqual(printer.chunkBuffer(new Uint8Array(0)), []);

  // 45-byte Uint8Array -> [20, 20, 5]
  var bytes = new Uint8Array(45);
  for (var i = 0; i < 45; i++) bytes[i] = i & 0xFF;
  var chunks = printer.chunkBuffer(bytes);
  assert.strictEqual(chunks.length, 3);
  assert.strictEqual(chunks[0] instanceof ArrayBuffer, true);
  assert.strictEqual(chunks[0].byteLength, 20);
  assert.strictEqual(chunks[1].byteLength, 20);
  assert.strictEqual(chunks[2].byteLength, 5);

  // Subarray with non-zero byteOffset must produce tight independent ArrayBuffer
  var sub = bytes.subarray(10, 35); // 25 bytes
  var subChunks = printer.chunkBuffer(sub, 20);
  assert.strictEqual(subChunks.length, 2);
  assert.strictEqual(subChunks[0].byteLength, 20);
  assert.strictEqual(subChunks[1].byteLength, 5);
  var reconstructed = [];
  for (var c = 0; c < subChunks.length; c++) {
    var v = new Uint8Array(subChunks[c]);
    for (var j = 0; j < v.length; j++) reconstructed.push(v[j]);
  }
  assert.deepStrictEqual(reconstructed, Array.from(sub));
});

test('MP-002: writeBleChunks sends chunks sequentially and propagates write failure', async function () {
  var origWx = global.wx;
  try {
    var calls = [];
    var inflight = 0;
    var maxInflight = 0;
    global.wx = {
      writeBLECharacteristicValue: function (opts) {
        inflight++;
        if (inflight > maxInflight) maxInflight = inflight;
        assert.ok(opts.value instanceof ArrayBuffer);
        assert.ok(opts.value.byteLength <= 20);
        calls.push(Array.from(new Uint8Array(opts.value)));
        setTimeout(function () {
          inflight--;
          opts.success({});
        }, 2);
      }
    };

    var payload = new Uint8Array(45);
    for (var i = 0; i < 45; i++) payload[i] = i + 1;

    var res = await printer.writeBleChunks({
      deviceId: 'DEV-1',
      serviceId: 'SVC-1',
      characteristicId: 'CHAR-1',
      writeType: 'write',
      buffer: payload
    });
    assert.strictEqual(maxInflight, 1, 'BLE chunks must be written strictly sequentially');
    assert.strictEqual(calls.length, 3);
    assert.strictEqual(res.totalChunks, 3);
    assert.strictEqual(res.totalBytes, 45);
    assert.deepStrictEqual([].concat.apply([], calls), Array.from(payload));

    // Error propagation on chunk 1 (2nd chunk) stops chunk 2 from being sent
    var failCalls = 0;
    global.wx = {
      writeBLECharacteristicValue: function (opts) {
        failCalls++;
        if (failCalls === 2) {
          opts.fail({ errMsg: 'writeBLECharacteristicValue:fail gatt disconnect' });
        } else {
          opts.success({});
        }
      }
    };

    await assert.rejects(
      async function () {
        await printer.writeBleChunks({
          deviceId: 'DEV-1',
          serviceId: 'SVC-1',
          characteristicId: 'CHAR-1',
          buffer: payload
        });
      },
      function (err) {
        assert.strictEqual(err.code, 'BLE_WRITE_FAILED');
        assert.strictEqual(err.chunkIndex, 1);
        assert.strictEqual(err.totalChunks, 3);
        return true;
      }
    );
    assert.strictEqual(failCalls, 2);
  } finally {
    global.wx = origWx;
  }
});

test('MP-002: discoverWritableCharacteristic prefers write and falls back to writeNoResponse', async function () {
  var origWx = global.wx;
  try {
    global.wx = {
      getBLEDeviceServices: function (opts) {
        opts.success({ services: [{ uuid: '1800' }, { uuid: '18F0' }] });
      },
      getBLEDeviceCharacteristics: function (opts) {
        if (opts.serviceId === '1800') {
          opts.success({ characteristics: [{ uuid: '2A00', properties: { read: true } }] });
        } else {
          opts.success({
            characteristics: [
              { uuid: '2AF0', properties: { notify: true } },
              { uuid: '2AF2', properties: { writeNoResponse: true } },
              { uuid: '2AF1', properties: { write: true } }
            ]
          });
        }
      }
    };

    var foundWrite = await printer.discoverWritableCharacteristic('DEV-1');
    assert.deepStrictEqual(foundWrite, {
      serviceId: '18F0',
      characteristicId: '2AF1',
      writeType: 'write'
    });

    // Fallback to writeNoResponse when only writeNoResponse exists
    global.wx.getBLEDeviceCharacteristics = function (opts) {
      opts.success({
        characteristics: [{ uuid: '2AF2', properties: { writeNoResponse: true } }]
      });
    };
    var foundNoResp = await printer.discoverWritableCharacteristic('DEV-1');
    assert.deepStrictEqual(foundNoResp, {
      serviceId: '1800',
      characteristicId: '2AF2',
      writeType: 'writeNoResponse'
    });
  } finally {
    global.wx = origWx;
  }
});

test('MP-002: printReceiptBuffer rejects honestly when unconnected and writes when connected', async function () {
  var origWx = global.wx;
  try {
    printer.disconnectPrinter({ closeAdapter: false });
    global.wx = {};
    await assert.rejects(
      async function () {
        await printer.printReceiptBuffer(new Uint8Array([0x1B, 0x40]));
      },
      /未连接蓝牙小票机/
    );

    var store = {};
    var written = [];
    var offFoundCalled = false;
    var offConnCalled = false;
    global.wx = {
      getStorageSync: function (k) { return store[k]; },
      setStorageSync: function (k, v) { store[k] = v; },
      removeStorageSync: function (k) { delete store[k]; },
      openBluetoothAdapter: function (opts) { opts.success({}); },
      createBLEConnection: function (opts) { opts.success({}); },
      closeBLEConnection: function (opts) { if (opts.complete) opts.complete(); },
      getBLEDeviceServices: function (opts) { opts.success({ services: [{ uuid: 'SVC-PRN' }] }); },
      getBLEDeviceCharacteristics: function (opts) {
        opts.success({ characteristics: [{ uuid: 'CHR-PRN', properties: { write: true } }] });
      },
      onBLEConnectionStateChange: function () {},
      offBluetoothDeviceFound: function () { offFoundCalled = true; },
      offBLEConnectionStateChange: function () { offConnCalled = true; },
      stopBluetoothDevicesDiscovery: function (opts) { if (opts.complete) opts.complete(); },
      writeBLECharacteristicValue: function (opts) {
        written.push(opts.value.byteLength);
        opts.success({});
      }
    };

    var connected = await printer.connectPrinter({ deviceId: 'PRN-001', name: 'GP-58MB' });
    assert.strictEqual(connected.deviceId, 'PRN-001');
    assert.strictEqual(printer.isConnected(), true);
    assert.strictEqual(store[printer.PRINTER_STORAGE_KEY].deviceId, 'PRN-001');

    var receiptBuf = printer.buildReceiptBuffer({ stallName: '测试摊位', totalAmount: 12.5 });
    var printRes = await printer.printReceiptBuffer(receiptBuf);
    assert.strictEqual(printRes.totalBytes, receiptBuf.length);
    assert.ok(written.every(function (len) { return len > 0 && len <= 20; }));

    printer.disconnectPrinter({ closeAdapter: false });
    assert.strictEqual(printer.isConnected(), false);
    assert.strictEqual(offConnCalled, true);
  } finally {
    printer.disconnectPrinter({ closeAdapter: false });
    global.wx = origWx;
  }
});
