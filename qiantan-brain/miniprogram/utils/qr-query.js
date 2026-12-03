/**
 * 扫「普通链接二维码」进入小程序的 q 参数解析（menu / trace 两页共用）。
 *
 * 微信约定：options.q 是整条 URL 的 encodeURIComponent 结果
 * （如 https%3A%2F%2Fhost%2Fc%3Fcode%3DABC，串内 ?/= 均被编码）。
 * 直接对原串 split('&'/'=') 会得到空结果；必须先整体解码，
 * 再取 '?' 之后子串按普通 query 解析。
 */
function safeDecode(s) {
  try {
    return decodeURIComponent(String(s));
  } catch (e) {
    // 畸形百分号编码（如孤立 %）按原样返回，避免 decodeURIComponent 抛错中断扫码链路
    return String(s);
  }
}

/**
 * 解析扫码 q 参数，返回 {key: value} 键值对（如 {code: 'abc123'}）。
 * @param {string} q 微信扫码进入时的 options.q 原始串
 */
function parseScanQuery(q) {
  var decoded = safeDecode(q || '');
  var idx = decoded.indexOf('?');
  // 无 '?' 时按「传入即 query 串」处理（与旧 menu 页行为兼容）
  var qs = idx >= 0 ? decoded.slice(idx + 1) : decoded;
  var result = {};
  if (!qs) return result;
  var pairs = qs.split('&');
  for (var i = 0; i < pairs.length; i++) {
    var parts = pairs[i].split('=');
    if (parts.length === 2) result[safeDecode(parts[0])] = safeDecode(parts[1]);
  }
  return result;
}

module.exports = {
  parseScanQuery: parseScanQuery,
};
