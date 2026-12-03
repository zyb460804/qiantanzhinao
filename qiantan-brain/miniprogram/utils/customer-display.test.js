const test = require('node:test');
const assert = require('node:assert');
const display = require('./customer-display');

test('customer-display · initialization and clear commands', () => {
  const initBuf = display.init();
  assert.ok(initBuf instanceof Uint8Array);
  // ESC @, CLR, ESC _ 0, ESC s 0
  assert.strictEqual(initBuf[0], 0x1B);
  assert.strictEqual(initBuf[1], 0x40);
  assert.strictEqual(initBuf[2], 0x0C);

  const clearBuf = display.clear();
  assert.ok(clearBuf instanceof Uint8Array);
  assert.strictEqual(clearBuf[0], 0x0C);
  assert.strictEqual(clearBuf[1], 0x1B);
  assert.strictEqual(clearBuf[2], 0x73);
});

test('customer-display · status lights control', () => {
  // Price light
  const lightPrice = display.setStatusLight(display.STATUS_LIGHT.PRICE);
  assert.deepStrictEqual(Array.from(lightPrice), [0x1B, 0x73, 1]);

  // Total light
  const lightTotal = display.setStatusLight(display.STATUS_LIGHT.TOTAL);
  assert.deepStrictEqual(Array.from(lightTotal), [0x1B, 0x73, 2]);

  // Payment light
  const lightPay = display.setStatusLight(display.STATUS_LIGHT.PAYMENT);
  assert.deepStrictEqual(Array.from(lightPay), [0x1B, 0x73, 3]);

  // Change light
  const lightChange = display.setStatusLight(display.STATUS_LIGHT.CHANGE);
  assert.deepStrictEqual(Array.from(lightChange), [0x1B, 0x73, 4]);

  // All off
  const lightOff = display.setStatusLight(display.STATUS_LIGHT.ALL_OFF);
  assert.deepStrictEqual(Array.from(lightOff), [0x1B, 0x73, 0]);
});

test('customer-display · price, total, payment, change amount display', () => {
  // Price: 12.50
  const priceBuf = display.displayPrice(12.5);
  assert.ok(priceBuf instanceof Uint8Array);
  // ESC s 1 (status light) + ESC Q A 12.50 CR
  assert.strictEqual(priceBuf[0], 0x1B);
  assert.strictEqual(priceBuf[1], 0x73);
  assert.strictEqual(priceBuf[2], 0x01); // light 1
  assert.strictEqual(priceBuf[3], 0x1B);
  assert.strictEqual(priceBuf[4], 0x51);
  assert.strictEqual(priceBuf[5], 0x41); // 'A'
  // '1', '2', '.', '5', '0'
  assert.strictEqual(String.fromCharCode(priceBuf[6]), '1');
  assert.strictEqual(String.fromCharCode(priceBuf[7]), '2');
  assert.strictEqual(String.fromCharCode(priceBuf[8]), '.');
  assert.strictEqual(String.fromCharCode(priceBuf[9]), '5');
  assert.strictEqual(String.fromCharCode(priceBuf[10]), '0');
  // CR (0x0D)
  assert.strictEqual(priceBuf[11], 0x0D);

  // Total: 88.00
  const totalBuf = display.displayTotal('88');
  assert.strictEqual(totalBuf[2], 0x02); // light 2
  assert.strictEqual(String.fromCharCode(totalBuf[6]), '8');
  assert.strictEqual(String.fromCharCode(totalBuf[7]), '8');

  // Change: 2.00
  const changeBuf = display.displayChange(2);
  assert.strictEqual(changeBuf[2], 0x04); // light 4
  assert.strictEqual(String.fromCharCode(changeBuf[6]), '2');
});

test('customer-display · welcome banner', () => {
  const welcomeBuf = display.displayWelcome('READY');
  assert.ok(welcomeBuf instanceof Uint8Array);
  assert.strictEqual(welcomeBuf[0], 0x0C); // CLR
  const str = String.fromCharCode(...welcomeBuf.slice(4));
  assert.strictEqual(str, 'READY');
});
