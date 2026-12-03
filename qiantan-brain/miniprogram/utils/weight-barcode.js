/**
 * 生鲜称重计价码解析（EAN-13 变体）— 纯函数模块，不依赖 wx，可在 Node 环境单测。
 *
 * 码位（共 13 位纯数字，N9 G3 与后端 A12b 的接口契约，不得擅自改名）：
 *   [0..1]   前缀 20-29（生鲜计价码标识）
 *   [2..6]   5 位商品码（skuCode，保留前导零）
 *   [7..11]  5 位重量 / 数量位（按 3 位小数解析，单位与 SKU 一致，菜摊为「斤」）
 *   [12]     1 位 MOD-10 校验位（EAN-13 标准加权：奇数位×1、偶数位×3）
 *
 * 安全口径（硬约束）：
 *   - 计价码里的「金额位」一律忽略：本模块只输出 qty（重量/数量），
 *     返回值不含任何 amount / price 字段；金额由后端按 SKU 单价 × qty 重算。
 *   - 非法输入一律优雅返回 { ok:false, reason:'中文原因' }，绝不抛异常。
 *
 * 本模块不含任何金额 / COGS / 退款 / 日结逻辑，也不发起网络请求。
 */
'use strict';

/** 5 位数据位的隐含小数位数（3 → 0.001 斤精度）。 */
var WEIGHT_SCALE = 1000;

/** 前缀须为 20-29。 */
var PREFIX_RE = /^2[0-9]/;

/**
 * EAN-13 标准 MOD-10 校验位：前 12 位按「奇数位×1、偶数位×3」求和，
 * 校验位 = (10 - sum % 10) % 10。单独导出便于构造合法测试码。
 * @param {string} first12 - 前 12 位纯数字
 * @returns {number} 0-9
 */
function mod10CheckDigit(first12) {
  var sum = 0;
  for (var i = 0; i < 12; i++) {
    sum += Number(first12.charAt(i)) * (i % 2 === 0 ? 1 : 3);
  }
  return (10 - (sum % 10)) % 10;
}

/**
 * 解析生鲜称重计价码。
 * @param {string|number} raw - wx.scanCode 返回的 result（或任意输入）
 * @returns {{ok:boolean, barcode:string, skuCode:string, qty:number, reason:string}}
 *   ok=true 时 barcode 为规整后的 13 位码、skuCode 为 5 位商品码、qty 为重量/数量；
 *   ok=false 时 qty=0、skuCode=''、reason 为中文原因，绝不抛异常。
 */
function parseWeightBarcode(raw) {
  var code = (raw === null || raw === undefined) ? '' : String(raw).trim();

  function fail(reason) {
    return { ok: false, barcode: code, skuCode: '', qty: 0, reason: reason };
  }

  if (!code) return fail('条码为空，请重新扫描');
  if (!/^\d+$/.test(code)) return fail('条码必须为 13 位纯数字，不含字母或符号');
  if (code.length > 13) return fail('条码超长，仅支持 13 位 EAN-13 生鲜计价码');
  if (code.length < 13) return fail('条码长度不足 13 位，请重新扫描');
  if (!PREFIX_RE.test(code)) return fail('非生鲜计价码（前缀须为 20-29）');

  var body = code.slice(0, 12);
  if (mod10CheckDigit(body) !== Number(code.charAt(12))) {
    return fail('校验位错误，条码可能扫描有误，请重新扫码');
  }

  var skuCode = code.slice(2, 7);
  // 5 位数据位统一按「重量 / 数量」解析（3 位小数）。
  // 计价码若以金额编码，该金额位同样只被当作数量处理，绝不作为金额提交/返回。
  var qty = Number(code.slice(7, 12)) / WEIGHT_SCALE;
  if (!(qty > 0)) return fail('计价码重量/数量为 0，请重新称重后再扫');

  return { ok: true, barcode: code, skuCode: skuCode, qty: qty, reason: '' };
}

module.exports = {
  parseWeightBarcode: parseWeightBarcode,
  mod10CheckDigit: mod10CheckDigit,
  WEIGHT_SCALE: WEIGHT_SCALE,
};
