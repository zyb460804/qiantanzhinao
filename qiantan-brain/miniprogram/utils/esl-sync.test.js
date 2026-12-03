var test = require('node:test');
var assert = require('node:assert');
var esl = require('./esl-sync');

test('esl-sync · CRC16 checksum calculation', function (t) {
  var bytes = [0xAA, 0x55, 0x03, 0xE9, 0x01, 0x90];
  var crc1 = esl.calculateCrc16(bytes);
  assert.ok(typeof crc1 === 'number');
  assert.ok(crc1 >= 0 && crc1 <= 0xFFFF);

  // 相同输入产生相同输出
  var crc2 = esl.calculateCrc16(bytes);
  assert.strictEqual(crc1, crc2);
});

test('esl-sync · single ESL packet builder', function (t) {
  var item = {
    tagId: 1001,
    name: '菠菜',
    originalPrice: 4.50,
    currentPrice: 3.60,
    unit: '斤',
    promoTag: esl.PROMO_TAGS.CLEARANCE,
    redHighlight: true
  };

  var packet = esl.buildEslPacket(item);
  assert.ok(packet instanceof Uint8Array);
  assert.strictEqual(packet.length, 20); // 严格 20 字节 BLE MTU

  // 验证 Magic header
  assert.strictEqual(packet[0], 0xAA);
  assert.strictEqual(packet[1], 0x55);

  // 验证 TagId = 1001 (0x03E9)
  assert.strictEqual(packet[2], 0x03);
  assert.strictEqual(packet[3], 0xE9);

  // 验证原价 450 分 (0x01C2)
  assert.strictEqual(packet[4], 0x01);
  assert.strictEqual(packet[5], 0xC2);

  // 验证现价 360 分 (0x0168)
  assert.strictEqual(packet[6], 0x01);
  assert.strictEqual(packet[7], 0x68);

  // 单位 = 斤 (0x01)
  assert.strictEqual(packet[8], 0x01);
  // 标签 = CLEARANCE (0x01)
  assert.strictEqual(packet[9], 0x01);
  // 红色高亮 = 1
  assert.strictEqual(packet[10], 0x01);
});

test('esl-sync · batch clearance packets generation', function (t) {
  var goods = [
    { name: '西红柿', price: 3.0, unit: '斤' },
    { name: '脆黄瓜', price: 4.0, unit: '斤' }
  ];

  var batch = esl.buildBatchClearancePackets(goods, 0.8);
  assert.strictEqual(batch.length, 2);

  assert.strictEqual(batch[0].name, '西红柿');
  assert.strictEqual(batch[0].originalPrice, 3.0);
  assert.strictEqual(batch[0].discountedPrice, 2.4);
  assert.ok(batch[0].packet instanceof Uint8Array);
  assert.strictEqual(batch[0].packet.length, 20);

  assert.strictEqual(batch[1].name, '脆黄瓜');
  assert.strictEqual(batch[1].discountedPrice, 3.2);
});
