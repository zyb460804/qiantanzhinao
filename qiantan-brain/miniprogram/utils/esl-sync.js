/**
 * 墨水屏电子价签 (ESL) BLE 蓝牙联动同步协议 — utils/esl-sync.js
 *
 * 核心特性：
 *   1. 纯前端离线组装 2.13/2.9 寸三色电子墨水屏 (B/W/Red) 的 BLE GATT 广播包与数据帧。
 *   2. 支持生鲜品名、原价、现价、计量单位、FEFO 出清促销标签、红黄黑颜色反显控制。
 *   3. 内置 XOR 与 CRC16 校验算法，保障弱网/菜市高干扰环境下的价签刷新抗噪性。
 *   4. 支持多价签批量批次排队发送，与晚市 FEFO 阶梯出清规则无缝联动。
 */

// 电子价签促销标签代码表
var PROMO_TAGS = {
  NONE: 0x00,           // 无标签 (正常显示)
  CLEARANCE: 0x01,      // 晚市出清 (红色底白字反显)
  FEFO_EXPIRING: 0x02,  // 临期保鲜 (红色警示字)
  BUY_ONE_FREE: 0x03,   // 买一送一
  SPECIAL_TODAY: 0x04,  // 今日特价
  MEMBER_ONLY: 0x05     // 熟客特惠
};

// 常见生鲜计量单位代码
var UNIT_CODES = {
  '斤': 0x01,
  '公斤': 0x02,
  '500g': 0x01,
  'kg': 0x02,
  '把': 0x03,
  '盒': 0x04,
  '袋': 0x05,
  '根': 0x06,
  '个': 0x07,
  '份': 0x08
};

/**
 * 计算简单校验和 (XOR Checksum)
 */
function calculateXorChecksum(bytes) {
  var checksum = 0;
  for (var i = 0; i < bytes.length; i++) {
    checksum ^= bytes[i];
  }
  return checksum & 0xFF;
}

/**
 * 计算标准 CRC16 校验码 (CCITT: x16 + x12 + x5 + 1, init 0xFFFF)
 */
function calculateCrc16(bytes) {
  var crc = 0xFFFF;
  for (var i = 0; i < bytes.length; i++) {
    crc ^= (bytes[i] << 8);
    for (var j = 0; j < 8; j++) {
      if ((crc & 0x8000) !== 0) {
        crc = ((crc << 1) ^ 0x1021) & 0xFFFF;
      } else {
        crc = (crc << 1) & 0xFFFF;
      }
    }
  }
  return crc;
}

/**
 * 构建单个电子价签 (ESL) 数据刷新帧
 * 协议帧结构 (20 字节标准 BLE MTU 适配):
 * [0-1]: Magic (0xAA, 0x55)
 * [2-3]: TagId (16-bit)
 * [4-5]: 原价 (分, 例如 450 = ¥4.50)
 * [6-7]: 现价 (分, 例如 360 = ¥3.60)
 * [8]:   单位代码 (0x01=斤, 0x03=把...)
 * [9]:   促销标签 (PROMO_TAGS)
 * [10]:  红色反显模式 (1: 红字高亮, 0: 经典黑白)
 * [11-17]: 商品名短码 UTF-8 (最多 7 字节，截断对齐)
 * [18-19]: CRC16 校验码 (High, Low)
 */
function buildEslPacket(item) {
  var data = item || {};
  var magic = [0xAA, 0x55];

  // 1. Tag ID (0 ~ 65535)
  var tagId = Number(data.tagId || 1) & 0xFFFF;
  var tagHigh = (tagId >> 8) & 0xFF;
  var tagLow = tagId & 0xFF;

  // 2. 原价与现价 (转分为单位整数，防浮点精度问题)
  var origCents = Math.round((Math.abs(Number(data.originalPrice || 0)) + Number.EPSILON) * 100) & 0xFFFF;
  var currCents = Math.round((Math.abs(Number(data.currentPrice || data.originalPrice || 0)) + Number.EPSILON) * 100) & 0xFFFF;

  var origH = (origCents >> 8) & 0xFF;
  var origL = origCents & 0xFF;
  var currH = (currCents >> 8) & 0xFF;
  var currL = currCents & 0xFF;

  // 3. 单位与标签
  var unit = UNIT_CODES[String(data.unit || '').trim()] || 0x01; // 默认'斤'
  var promo = data.promoTag !== undefined ? data.promoTag : (currCents < origCents ? PROMO_TAGS.CLEARANCE : PROMO_TAGS.NONE);
  var redHighlight = data.redHighlight ? 1 : (promo > 0 ? 1 : 0);

  // 4. 商品名 (7 字节)
  var nameStr = String(data.name || '').slice(0, 4); // 中文约 2~3 字
  var nameBytes = [];
  for (var i = 0; i < nameStr.length; i++) {
    var code = nameStr.charCodeAt(i);
    if (code < 0x80) {
      nameBytes.push(code);
    } else {
      // 简单截取双字节
      nameBytes.push((code >> 8) & 0xFF);
      nameBytes.push(code & 0xFF);
    }
  }
  while (nameBytes.length < 7) {
    nameBytes.push(0x20); // 空格填充
  }
  nameBytes = nameBytes.slice(0, 7);

  // 拼装前 18 字节
  var rawBytes = [
    magic[0], magic[1],
    tagHigh, tagLow,
    origH, origL,
    currH, currL,
    unit,
    promo,
    redHighlight
  ].concat(nameBytes);

  // 5. 计算 CRC16 校验码
  var crc = calculateCrc16(rawBytes);
  var crcH = (crc >> 8) & 0xFF;
  var crcL = crc & 0xFF;

  rawBytes.push(crcH);
  rawBytes.push(crcL);

  return new Uint8Array(rawBytes);
}

/**
 * 批量将全摊出清商品打包成价签广播更新队列
 */
function buildBatchClearancePackets(goodsList, discountRate) {
  var rate = Number(discountRate) > 0 && Number(discountRate) <= 1 ? Number(discountRate) : 0.8;
  var packets = [];
  var list = goodsList || [];

  for (var i = 0; i < list.length; i++) {
    var it = list[i];
    var orig = Number(it.price || it.originalPrice || 0);
    var curr = Math.round(orig * rate * 10) / 10; // 保留一位小数或两分
    var packet = buildEslPacket({
      tagId: it.tagId || (1001 + i),
      name: it.name,
      originalPrice: orig,
      currentPrice: curr,
      unit: it.unit || '斤',
      promoTag: PROMO_TAGS.CLEARANCE,
      redHighlight: true
    });
    packets.push({
      tagId: it.tagId || (1001 + i),
      name: it.name,
      originalPrice: orig,
      discountedPrice: curr,
      packet: packet
    });
  }

  return packets;
}

module.exports = {
  PROMO_TAGS: PROMO_TAGS,
  UNIT_CODES: UNIT_CODES,
  calculateXorChecksum: calculateXorChecksum,
  calculateCrc16: calculateCrc16,
  buildEslPacket: buildEslPacket,
  buildBatchClearancePackets: buildBatchClearancePackets
};
