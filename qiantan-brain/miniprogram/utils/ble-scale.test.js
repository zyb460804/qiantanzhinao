const { describe, it } = require('node:test');
const assert = require('node:assert');
const bleScale = require('./ble-scale');

function strToBuffer(str) {
  const buf = new ArrayBuffer(str.length);
  const u8 = new Uint8Array(buf);
  for (let i = 0; i < str.length; i++) {
    u8[i] = str.charCodeAt(i);
  }
  return buf;
}

describe('ble-scale · parseScaleData 蓝牙秤数据协议解析', () => {
  it('parses ASCII scale reading with kg unit and converts to 斤 (×2)', () => {
    // "ST,GS,+01.250kg" -> 1.250 kg = 2.50 斤
    const buf = strToBuffer('ST,GS,+01.250kg');
    const res = bleScale.parseScaleData(buf);
    assert.strictEqual(res, '2.50');
  });

  it('parses ASCII scale reading in 斤 without unit conversion', () => {
    // "WN: 03.45" -> 3.45 斤
    const buf = strToBuffer('WN: 03.45');
    const res = bleScale.parseScaleData(buf);
    assert.strictEqual(res, '3.45');
  });

  it('parses classic binary scale payload (big-endian 2-byte integer / 100)', () => {
    // 4-byte buffer: header 0x02, high-byte 0x01, low-byte 0x2C (300 -> 3.00 斤), checksum 0x03
    const buf = new ArrayBuffer(4);
    const u8 = new Uint8Array(buf);
    u8[0] = 0x02;
    u8[1] = 0x01;
    u8[2] = 0x2C;
    u8[3] = 0x03;
    const res = bleScale.parseScaleData(buf);
    assert.strictEqual(res, '3.00');
  });

  it('handles null, undefined, or empty buffer gracefully returning null', () => {
    assert.strictEqual(bleScale.parseScaleData(null), null);
    assert.strictEqual(bleScale.parseScaleData(undefined), null);
    assert.strictEqual(bleScale.parseScaleData(new ArrayBuffer(0)), null);
  });

  it('returns null for non-numeric corrupted ASCII frames', () => {
    const buf = strToBuffer('ERROR_COMM_TIMEOUT');
    const res = bleScale.parseScaleData(buf);
    assert.strictEqual(res, null);
  });

  it('parses METTLER TOLEDO MT-SICS protocol (stable and dynamic)', () => {
    // Stable: S S 1.250 kg -> 2.50 斤
    const bufStable = strToBuffer('S S      1.250 kg\r\n');
    const packetStable = bleScale.parseScalePacket(bufStable);
    assert.ok(packetStable);
    assert.strictEqual(packetStable.brand, 'TOLEDO');
    assert.strictEqual(packetStable.weightJin, '2.50');
    assert.strictEqual(packetStable.isStable, true);

    // Dynamic: S D 0.800 kg -> 1.60 斤
    const bufDynamic = strToBuffer('S D      0.800 kg\r\n');
    const packetDynamic = bleScale.parseScalePacket(bufDynamic);
    assert.ok(packetDynamic);
    assert.strictEqual(packetDynamic.brand, 'TOLEDO');
    assert.strictEqual(packetDynamic.weightJin, '1.60');
    assert.strictEqual(packetDynamic.isStable, false);
  });

  it('parses DAHUA TM protocol frame', () => {
    // STX (0x02) + 'S' (stable) + 'N' (net) + '001500' (1.500kg) + 'kg' + ETX (0x03)
    const buf = strToBuffer('\x02SN001500kg\x03');
    const packet = bleScale.parseScalePacket(buf, 'DAHUA');
    assert.ok(packet);
    assert.strictEqual(packet.brand, 'DAHUA');
    assert.strictEqual(packet.weightJin, '3.00');
    assert.strictEqual(packet.isStable, true);
    assert.strictEqual(bleScale.parseScaleData(buf), '3.00');
  });

  it('parses DIGI SM protocol frame', () => {
    // 0x02 + '0' + Status(0x01: stable) + '002000' (2.000kg) + 0x03
    const u8 = new Uint8Array([0x02, 0x30, 0x01, 0x30, 0x30, 0x32, 0x30, 0x30, 0x30, 0x03]);
    const packet = bleScale.parseScalePacket(u8.buffer, 'DIGI');
    assert.ok(packet);
    assert.strictEqual(packet.brand, 'DIGI');
    assert.strictEqual(packet.weightJin, '4.00'); // 2kg = 4斤
    assert.strictEqual(packet.isStable, true);
  });

  it('parses KAIFENG commercial BLE packet (0xAA 0x55)', () => {
    // Header 0xAA 0x55, status 0x01 (stable, kg), weight 1250 -> 1.250kg = 2.50 斤
    const u8 = new Uint8Array([0xAA, 0x55, 0x01, 0x04, 0xE2, 0x00, 0x00]); // 0x04E2 = 1250
    const packet = bleScale.parseScalePacket(u8.buffer, 'KAIFENG');
    assert.ok(packet);
    assert.strictEqual(packet.brand, 'KAIFENG');
    assert.strictEqual(packet.weightJin, '2.50');
    assert.strictEqual(packet.isStable, true);
  });

  it('converts generic ASCII grams (g) to 斤 properly', () => {
    // 500g = 0.5kg = 1.00 斤
    const buf = strToBuffer('ST,GS,+500g');
    const res = bleScale.parseScaleData(buf);
    assert.strictEqual(res, '1.00');
  });

  it('parses DAHUA TM protocol frames in g mode (fixed-point & decimal) without 1000x inflation', () => {
    // 6-digit fixed-point (3 implied decimals): 500000 -> 500.000 g -> 1.00 斤
    const p1 = bleScale.parseScalePacket(strToBuffer('\x02SN500000g\x03'), 'DAHUA');
    assert.ok(p1);
    assert.strictEqual(p1.brand, 'DAHUA');
    assert.strictEqual(p1.rawUnit, 'g');
    assert.strictEqual(p1.weightJin, '1.00');
    assert.strictEqual(p1.weightKg, '0.500');
    assert.strictEqual(p1.isStable, true);
    assert.strictEqual(p1.isTare, true);

    // AUTO mode also picks up DAHUA gram frame accurately
    const pAuto = bleScale.parseScalePacket(strToBuffer('\x02SN500000g\x03'));
    assert.ok(pAuto);
    assert.strictEqual(pAuto.brand, 'DAHUA');
    assert.strictEqual(pAuto.weightJin, '1.00');

    // Explicit decimal gram frame: \x02SN500.0g\x03 -> 1.00 斤
    const pDec = bleScale.parseScalePacket(strToBuffer('\x02SN500.0g\x03'));
    assert.ok(pDec);
    assert.strictEqual(pDec.brand, 'DAHUA');
    assert.strictEqual(pDec.weightJin, '1.00');

    // Unstable zero frame
    const pZero = bleScale.parseScalePacket(strToBuffer('\x02UN000000g\x03'));
    assert.ok(pZero);
    assert.strictEqual(pZero.weightJin, '0.00');
    assert.strictEqual(pZero.isStable, false);
    assert.strictEqual(pZero.isZero, true);
  });

  it('handles spaced positive, zero, negative, and lb/oz generic ASCII frames safely', () => {
    const pPos = bleScale.parseScalePacket(strToBuffer('ST,GS,+  500.0g'));
    assert.ok(pPos);
    assert.strictEqual(pPos.weightJin, '1.00');
    assert.strictEqual(pPos.weightKg, '0.500');
    assert.strictEqual(pPos.isStable, true);
    assert.strictEqual(pPos.isTare, false);
    assert.strictEqual(pPos.isZero, false);

    assert.strictEqual(bleScale.parseScaleData(strToBuffer('ST,GS,+ 1000.0g')), '2.00');
    assert.strictEqual(bleScale.parseScaleData(strToBuffer('ST,GS,+   250g')), '0.50');

    const pUsNt = bleScale.parseScalePacket(strToBuffer('US,NT,+  500.0g'));
    assert.ok(pUsNt);
    assert.strictEqual(pUsNt.weightJin, '1.00');
    assert.strictEqual(pUsNt.isStable, false);
    assert.strictEqual(pUsNt.isTare, true);

    // Zero normalization (-0 -> 0.00)
    const pZeroPos = bleScale.parseScalePacket(strToBuffer('ST,GS,+   0.0g'));
    assert.strictEqual(pZeroPos.weightJin, '0.00');
    assert.strictEqual(pZeroPos.isZero, true);

    const pZeroNeg = bleScale.parseScalePacket(strToBuffer('ST,GS,-   0.0g'));
    assert.strictEqual(pZeroNeg.weightJin, '0.00');
    assert.strictEqual(pZeroNeg.weightKg, '0.000');
    assert.strictEqual(pZeroNeg.isZero, true);

    // Negative spaced and unspaced frames MUST return null (never +1.00!)
    assert.strictEqual(bleScale.parseScalePacket(strToBuffer('ST,GS,-500.0g')), null);
    assert.strictEqual(bleScale.parseScalePacket(strToBuffer('ST,GS,-  500.0g')), null);

    // lb and oz units
    assert.strictEqual(bleScale.parseScaleData(strToBuffer('ST,GS,+1.00lb')), '0.91');
    assert.strictEqual(bleScale.parseScaleData(strToBuffer('ST,GS,+16.0oz')), '0.91');
  });

  it('rejects negative and invalid TOLEDO MT-SICS frames even in AUTO mode', () => {
    const pGram = bleScale.parseScalePacket(strToBuffer('S S     500.0 g\r\n'));
    assert.ok(pGram);
    assert.strictEqual(pGram.brand, 'TOLEDO');
    assert.strictEqual(pGram.weightJin, '1.00');

    assert.strictEqual(bleScale.parseScalePacket(strToBuffer('S S    -1.250 kg\r\n')), null);
    assert.strictEqual(bleScale.parseScalePacket(strToBuffer('S S -  1.250 kg\r\n')), null);
    assert.strictEqual(bleScale.parseScalePacket(strToBuffer('S I     0.000 kg\r\n')), null);
  });
});
