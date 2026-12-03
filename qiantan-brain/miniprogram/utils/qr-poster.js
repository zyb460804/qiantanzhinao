/**
 * 纯前端离线点单码与海报绘制引擎 — utils/qr-poster.js
 *
 * 核心特性：
 *   1. 纯前端零依赖 ISO/IEC 18004 标准 QR 二维码编码引擎（支持 Version 1–40、
 *      纠错等级 L/M/Q/H、UTF-8 字节流编码、GF(256) 0x11D Reed-Solomon 纠错、
 *      短/长分块交织、BCH 格式/版本信息、8 种掩码与 4 项 ISO 惩罚分选优）。
 *   2. Canvas 2D 离线海报合成管线：生成包含摊位招牌、点单说明、高清点单码（EC 'H'
 *      + 4 模块白边静区 + 中心「摊」字白环保护）、多渠道支付徽章的立牌海报。
 *   3. 零外部依赖、DPR 高清适配、CommonJS ES5 兼容语法。
 */

var EC_INDEX = { L: 0, M: 1, Q: 2, H: 3 };
var EC_FORMAT_BITS = [1, 0, 3, 2]; // L=01(1), M=00(0), Q=11(3), H=10(2)

// ISO/IEC 18004 表 9：各版本各纠错等级单块纠错码字数 (index 1..40)
var ECC_CODEWORDS_PER_BLOCK = [
  [-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30], // L
  [-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28], // M
  [-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30], // Q
  [-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30]  // H
];

// ISO/IEC 18004 表 9：各版本各纠错等级纠错块总数 (index 1..40)
var NUM_ERROR_CORRECTION_BLOCKS = [
  [-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25], // L
  [-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49], // M
  [-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68], // Q
  [-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81]  // H
];

/**
 * 纯 JS UTF-8 编码器（正确处理代理对与孤立代理字符）
 * @param {string} str
 * @returns {number[]}
 */
function encodeUtf8(str) {
  var bytes = [];
  for (var i = 0; i < str.length; i++) {
    var code = str.charCodeAt(i);
    if (code < 0x80) {
      bytes.push(code);
    } else if (code < 0x800) {
      bytes.push(0xC0 | (code >> 6));
      bytes.push(0x80 | (code & 0x3F));
    } else if (code >= 0xD800 && code <= 0xDBFF) {
      if (i + 1 < str.length) {
        var next = str.charCodeAt(i + 1);
        if (next >= 0xDC00 && next <= 0xDFFF) {
          var cp = 0x10000 + ((code - 0xD800) << 10) + (next - 0xDC00);
          bytes.push(0xF0 | (cp >> 18));
          bytes.push(0x80 | ((cp >> 12) & 0x3F));
          bytes.push(0x80 | ((cp >> 6) & 0x3F));
          bytes.push(0x80 | (cp & 0x3F));
          i += 1;
          continue;
        }
      }
      // 孤立高代理回退 U+FFFD
      bytes.push(0xEF, 0xBF, 0xBD);
    } else if (code >= 0xDC00 && code <= 0xDFFF) {
      // 孤立低代理回退 U+FFFD
      bytes.push(0xEF, 0xBF, 0xBD);
    } else {
      bytes.push(0xE0 | (code >> 12));
      bytes.push(0x80 | ((code >> 6) & 0x3F));
      bytes.push(0x80 | (code & 0x3F));
    }
  }
  return bytes;
}

function normalizeEcLevel(ec) {
  var key = String(ec || 'M').toUpperCase();
  if (Object.prototype.hasOwnProperty.call(EC_INDEX, key)) {
    return key;
  }
  return 'M';
}

function getNumRawDataModules(version) {
  var r = (version === 1) ? 0 : (Math.floor(version / 7) + 2);
  return (16 * version + 128) * version + 64
    - (version < 2 ? 0 : (25 * r - 10) * r - 55)
    - (version < 7 ? 0 : 36);
}

function getTotalCodewords(version) {
  return Math.floor(getNumRawDataModules(version) / 8);
}

function getNumDataCodewords(version, ecIdx) {
  return getTotalCodewords(version)
    - ECC_CODEWORDS_PER_BLOCK[ecIdx][version] * NUM_ERROR_CORRECTION_BLOCKS[ecIdx][version];
}

function getByteCapacity(version, ecIdx) {
  var ccBits = (version <= 9) ? 8 : 16;
  return Math.floor((getNumDataCodewords(version, ecIdx) * 8 - 4 - ccBits) / 8);
}

function getAlignmentPositions(version) {
  if (version === 1) return [];
  var size = 4 * version + 17;
  var n = Math.floor(version / 7) + 2;
  var step = (version === 32) ? 26 : 2 * Math.ceil((4 * version + 4) / (2 * n - 2));
  var result = [6];
  for (var pos = size - 7; result.length < n; pos -= step) {
    result.splice(1, 0, pos);
  }
  return result;
}

// GF(256) 本原多项式 x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
function gfMul(x, y) {
  var z = 0;
  for (var i = 7; i >= 0; i--) {
    z = (z << 1) ^ ((z >>> 7) * 0x11D);
    z ^= ((y >>> i) & 1) * x;
  }
  return z;
}

function rsGeneratorPoly(degree) {
  var result = [];
  for (var i = 0; i < degree - 1; i++) {
    result.push(0);
  }
  result.push(1);
  var root = 1;
  for (var j = 0; j < degree; j++) {
    for (var k = 0; k < result.length; k++) {
      result[k] = gfMul(result[k], root);
      if (k + 1 < result.length) {
        result[k] ^= result[k + 1];
      }
    }
    root = gfMul(root, 0x02);
  }
  return result;
}

function rsRemainder(data, divisor) {
  var result = [];
  for (var i = 0; i < divisor.length; i++) {
    result.push(0);
  }
  for (var b = 0; b < data.length; b++) {
    var factor = data[b] ^ result.shift();
    result.push(0);
    for (var j = 0; j < divisor.length; j++) {
      result[j] ^= gfMul(divisor[j], factor);
    }
  }
  return result;
}

function pushBits(bitArr, val, len) {
  for (var i = len - 1; i >= 0; i--) {
    bitArr.push((val >>> i) & 1);
  }
}

function buildDataCodewords(utf8Bytes, version, ecIdx) {
  var dataCw = getNumDataCodewords(version, ecIdx);
  var dataCapBits = dataCw * 8;
  var ccBits = (version <= 9) ? 8 : 16;
  var bits = [];

  // Byte 模式指示符 (0100) + 字符计数 + UTF-8 字节流
  pushBits(bits, 0x4, 4);
  pushBits(bits, utf8Bytes.length, ccBits);
  for (var i = 0; i < utf8Bytes.length; i++) {
    pushBits(bits, utf8Bytes[i], 8);
  }

  // 结束符（最多 4 bit 0）+ 字节对齐补 0
  var termLen = Math.min(4, dataCapBits - bits.length);
  for (var t = 0; t < termLen; t++) {
    bits.push(0);
  }
  while (bits.length % 8 !== 0) {
    bits.push(0);
  }

  var codewords = [];
  for (var b = 0; b < bits.length; b += 8) {
    var byteVal = 0;
    for (var k = 0; k < 8; k++) {
      byteVal = (byteVal << 1) | bits[b + k];
    }
    codewords.push(byteVal);
  }

  // 交替填充码字 0xEC / 0x11
  var padToggle = 0;
  while (codewords.length < dataCw) {
    codewords.push(padToggle === 0 ? 0xEC : 0x11);
    padToggle ^= 1;
  }

  return codewords;
}

function addEccAndInterleave(dataCodewords, version, ecIdx) {
  var numBlocks = NUM_ERROR_CORRECTION_BLOCKS[ecIdx][version];
  var blockEccLen = ECC_CODEWORDS_PER_BLOCK[ecIdx][version];
  var rawCodewordsTotal = getTotalCodewords(version);
  var numShortBlocks = numBlocks - (rawCodewordsTotal % numBlocks);
  var shortBlockLen = Math.floor(rawCodewordsTotal / numBlocks);

  var rsDiv = rsGeneratorPoly(blockEccLen);
  var blocks = [];
  var offset = 0;
  for (var i = 0; i < numBlocks; i++) {
    var datLen = shortBlockLen - blockEccLen + (i < numShortBlocks ? 0 : 1);
    var dat = dataCodewords.slice(offset, offset + datLen);
    offset += datLen;
    var ecc = rsRemainder(dat, rsDiv);
    blocks.push({ data: dat, ecc: ecc });
  }

  var result = [];
  var maxDataLen = blocks[blocks.length - 1].data.length;
  for (var di = 0; di < maxDataLen; di++) {
    for (var bi = 0; bi < blocks.length; bi++) {
      if (di < blocks[bi].data.length) {
        result.push(blocks[bi].data[di]);
      }
    }
  }
  for (var ei = 0; ei < blockEccLen; ei++) {
    for (var bj = 0; bj < blocks.length; bj++) {
      result.push(blocks[bj].ecc[ei]);
    }
  }
  return result;
}

function applyMaskPattern(modules, isFunction, mask) {
  var size = modules.length;
  for (var r = 0; r < size; r++) {
    for (var c = 0; c < size; c++) {
      if (isFunction[r][c]) continue;
      var invert = false;
      if (mask === 0) invert = ((r + c) % 2) === 0;
      else if (mask === 1) invert = (r % 2) === 0;
      else if (mask === 2) invert = (c % 3) === 0;
      else if (mask === 3) invert = ((r + c) % 3) === 0;
      else if (mask === 4) invert = ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0;
      else if (mask === 5) invert = ((r * c) % 2 + (r * c) % 3) === 0;
      else if (mask === 6) invert = (((r * c) % 2 + (r * c) % 3) % 2) === 0;
      else if (mask === 7) invert = (((r + c) % 2 + (r * c) % 3) % 2) === 0;
      if (invert) {
        modules[r][c] ^= 1;
      }
    }
  }
}

function finderPenaltyCountPatterns(runHistory, size) {
  var n = runHistory[1];
  var core = n > 0 && runHistory[2] === n && runHistory[3] === n * 3 && runHistory[4] === n && runHistory[5] === n;
  return (core && runHistory[0] >= n * 4 && runHistory[6] >= n ? 1 : 0)
    + (core && runHistory[6] >= n * 4 && runHistory[0] >= n ? 1 : 0);
}

function finderPenaltyTerminateAndCount(currentRunColor, currentRunLength, runHistory, size) {
  if (currentRunColor) {
    runHistory.pop();
    runHistory.unshift(currentRunLength);
    currentRunLength = 0;
  }
  currentRunLength += size;
  runHistory.pop();
  runHistory.unshift(currentRunLength);
  return finderPenaltyCountPatterns(runHistory, size);
}

function getPenaltyScore(modules) {
  var size = modules.length;
  var result = 0;
  var PENALTY_N1 = 3;
  var PENALTY_N2 = 3;
  var PENALTY_N3 = 40;
  var PENALTY_N4 = 10;

  // N1 & N3: 水平扫描
  for (var r = 0; r < size; r++) {
    var runColor = 0;
    var runX = 0;
    var runHistory = [0, 0, 0, 0, 0, 0, 0];
    for (var c = 0; c < size; c++) {
      if (modules[r][c] === runColor) {
        runX++;
        if (runX === 5) result += PENALTY_N1;
        else if (runX > 5) result++;
      } else {
        runHistory.pop();
        runHistory.unshift(runX);
        if (!runColor) {
          result += finderPenaltyCountPatterns(runHistory, size) * PENALTY_N3;
        }
        runColor = modules[r][c];
        runX = 1;
      }
    }
    result += finderPenaltyTerminateAndCount(runColor !== 0, runX, runHistory, size) * PENALTY_N3;
  }

  // N1 & N3: 垂直扫描
  for (var col = 0; col < size; col++) {
    var runColorV = 0;
    var runY = 0;
    var runHistoryV = [0, 0, 0, 0, 0, 0, 0];
    for (var row = 0; row < size; row++) {
      if (modules[row][col] === runColorV) {
        runY++;
        if (runY === 5) result += PENALTY_N1;
        else if (runY > 5) result++;
      } else {
        runHistoryV.pop();
        runHistoryV.unshift(runY);
        if (!runColorV) {
          result += finderPenaltyCountPatterns(runHistoryV, size) * PENALTY_N3;
        }
        runColorV = modules[row][col];
        runY = 1;
      }
    }
    result += finderPenaltyTerminateAndCount(runColorV !== 0, runY, runHistoryV, size) * PENALTY_N3;
  }

  // N2: 2x2 同色块
  for (var y = 0; y < size - 1; y++) {
    for (var x = 0; x < size - 1; x++) {
      var color = modules[y][x];
      if (color === modules[y][x + 1] && color === modules[y + 1][x] && color === modules[y + 1][x + 1]) {
        result += PENALTY_N2;
      }
    }
  }

  // N4: 深浅模块比例偏离 50%
  var dark = 0;
  for (var dy = 0; dy < size; dy++) {
    for (var dx = 0; dx < size; dx++) {
      if (modules[dy][dx]) dark++;
    }
  }
  var total = size * size;
  var k = Math.ceil(Math.abs(dark * 20 - total * 10) / total) - 1;
  result += Math.max(0, k) * PENALTY_N4;

  return result;
}

/**
 * 完整 ISO/IEC 18004 QR 编码入口
 * @param {string} text 待编码文本
 * @param {number|Object} [versionOrOptions] 最小版本号或 { minVersion, version, ecLevel }
 * @returns {{ version: number, size: number, ecLevel: string, mask: number, modules: number[][] }}
 */
function encodeQr(text, versionOrOptions) {
  var str = (text === null || text === undefined) ? '' : String(text);
  var minVersion = 2;
  var ecLevel = 'M';

  if (typeof versionOrOptions === 'number' && !isNaN(versionOrOptions) && versionOrOptions >= 1) {
    minVersion = Math.min(40, Math.floor(versionOrOptions));
  } else if (versionOrOptions && typeof versionOrOptions === 'object') {
    var reqVer = versionOrOptions.minVersion !== undefined ? versionOrOptions.minVersion : versionOrOptions.version;
    if (typeof reqVer === 'number' && !isNaN(reqVer) && reqVer >= 1) {
      minVersion = Math.min(40, Math.floor(reqVer));
    }
    if (versionOrOptions.ecLevel) {
      ecLevel = normalizeEcLevel(versionOrOptions.ecLevel);
    }
  }

  var ecIdx = EC_INDEX[ecLevel];
  var utf8Bytes = encodeUtf8(str);

  var version = -1;
  for (var v = minVersion; v <= 40; v++) {
    if (utf8Bytes.length <= getByteCapacity(v, ecIdx)) {
      version = v;
      break;
    }
  }
  if (version === -1) {
    throw new RangeError('qr_data_too_long');
  }

  var size = 4 * version + 17;
  var modules = [];
  var isFunction = [];
  for (var r = 0; r < size; r++) {
    var mRow = [];
    var fRow = [];
    for (var c = 0; c < size; c++) {
      mRow.push(0);
      fRow.push(false);
    }
    modules.push(mRow);
    isFunction.push(fRow);
  }

  function setFunctionModule(row, col, isDark) {
    modules[row][col] = isDark ? 1 : 0;
    isFunction[row][col] = true;
  }

  function drawFormatBits(mask) {
    var data = (EC_FORMAT_BITS[ecIdx] << 3) | mask;
    var rem = data;
    for (var i = 0; i < 10; i++) {
      rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    }
    var bits = ((data << 10) | rem) ^ 0x5412;

    for (var j = 0; j <= 5; j++) {
      setFunctionModule(j, 8, ((bits >>> j) & 1) !== 0);
    }
    setFunctionModule(7, 8, ((bits >>> 6) & 1) !== 0);
    setFunctionModule(8, 8, ((bits >>> 7) & 1) !== 0);
    setFunctionModule(8, 7, ((bits >>> 8) & 1) !== 0);
    for (var k = 9; k < 15; k++) {
      setFunctionModule(8, 14 - k, ((bits >>> k) & 1) !== 0);
    }

    for (var m = 0; m < 8; m++) {
      setFunctionModule(8, size - 1 - m, ((bits >>> m) & 1) !== 0);
    }
    for (var n = 8; n < 15; n++) {
      setFunctionModule(size - 15 + n, 8, ((bits >>> n) & 1) !== 0);
    }
    // Dark Module (4 * V + 9, 8)
    setFunctionModule(size - 8, 8, true);
  }

  function drawVersionBits() {
    if (version < 7) return;
    var rem = version;
    for (var i = 0; i < 12; i++) {
      rem = (rem << 1) ^ ((rem >>> 11) * 0x1F25);
    }
    var bits = (version << 12) | rem;
    for (var j = 0; j < 18; j++) {
      var bit = ((bits >>> j) & 1) !== 0;
      var a = size - 11 + (j % 3);
      var b = Math.floor(j / 3);
      setFunctionModule(a, b, bit);
      setFunctionModule(b, a, bit);
    }
  }

  function drawFinderPattern(row, col) {
    for (var dy = -1; dy <= 7; dy++) {
      for (var dx = -1; dx <= 7; dx++) {
        var xx = col + dx;
        var yy = row + dy;
        if (xx >= 0 && xx < size && yy >= 0 && yy < size) {
          var dist = Math.max(Math.abs(dx - 3), Math.abs(dy - 3));
          setFunctionModule(yy, xx, dist !== 2 && dist !== 4);
        }
      }
    }
  }

  function drawAlignmentPattern(row, col) {
    for (var dy = -2; dy <= 2; dy++) {
      for (var dx = -2; dx <= 2; dx++) {
        var dist = Math.max(Math.abs(dx), Math.abs(dy));
        setFunctionModule(row + dy, col + dx, dist !== 1);
      }
    }
  }

  // 1. 定时线 (Row 6, Col 6)
  for (var ti = 0; ti < size; ti++) {
    setFunctionModule(6, ti, ti % 2 === 0);
    setFunctionModule(ti, 6, ti % 2 === 0);
  }

  // 2. 三大寻像图形 + 1 模块分隔白边
  drawFinderPattern(0, 0);
  drawFinderPattern(0, size - 7);
  drawFinderPattern(size - 7, 0);

  // 3. 校正图形 (Version >= 2)
  var alignPos = getAlignmentPositions(version);
  var numAlign = alignPos.length;
  for (var ai = 0; ai < numAlign; ai++) {
    for (var aj = 0; aj < numAlign; aj++) {
      if ((ai === 0 && aj === 0) || (ai === 0 && aj === numAlign - 1) || (ai === numAlign - 1 && aj === 0)) {
        continue;
      }
      drawAlignmentPattern(alignPos[ai], alignPos[aj]);
    }
  }

  // 4. 预留格式信息区 & 版本信息区 (Version >= 7)
  drawFormatBits(0);
  drawVersionBits();

  // 5. 生成数据码字 + RS 纠错码字并交织
  var dataCodewords = buildDataCodewords(utf8Bytes, version, ecIdx);
  var allCodewords = addEccAndInterleave(dataCodewords, version, ecIdx);

  // 6. Z 字形填充数据/纠错比特流
  var bitIdx = 0;
  var totalBits = allCodewords.length * 8;
  for (var right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    var upward = ((right + 1) & 2) === 0;
    for (var vert = 0; vert < size; vert++) {
      var rowIdx = upward ? (size - 1 - vert) : vert;
      for (var dx = 0; dx < 2; dx++) {
        var colIdx = right - dx;
        if (!isFunction[rowIdx][colIdx] && bitIdx < totalBits) {
          modules[rowIdx][colIdx] = (allCodewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1;
          bitIdx++;
        }
      }
    }
  }

  // 7. 评估 8 种掩码并选择总惩罚分最低者
  var bestMask = 0;
  var minPenalty = Infinity;
  for (var mask = 0; mask < 8; mask++) {
    applyMaskPattern(modules, isFunction, mask);
    drawFormatBits(mask);
    var penalty = getPenaltyScore(modules);
    if (penalty < minPenalty) {
      minPenalty = penalty;
      bestMask = mask;
    }
    applyMaskPattern(modules, isFunction, mask);
  }

  applyMaskPattern(modules, isFunction, bestMask);
  drawFormatBits(bestMask);

  return {
    version: version,
    size: size,
    ecLevel: ecLevel,
    mask: bestMask,
    modules: modules
  };
}

/**
 * 纯前端离线二维码二值矩阵生成器
 * @param {string} text 需要编码的文本
 * @param {number|Object} [versionOrOptions=2] 最小 QR 版本号 (默认 2) 或配置项
 * @returns {number[][]} 二维数组，1 代表深色块，0 代表浅色块
 */
function createQrMatrix(text, versionOrOptions) {
  return encodeQr(text, versionOrOptions).modules;
}

/**
 * 绘制摊位点单/买单立牌海报
 * @param {Object} canvas 微信 Canvas 2D 实例
 * @param {Object} [options] 配置项 { stallName, stallCode, qrUrl, slogan }
 *   qrUrl 必传：后端 /pos/customer-stall-code 下发的「备案 H5 前缀?code=<真码>」
 *   完整 URL。缺省一律拒绝渲染 —— 占位域名/演示码印出去即「点单码已失效」
 *   无效页（fail-closed，与 stall-settings / qr-image 端点同口径）。
 * @returns {Promise<string>} 返回生成的临时文件路径
 */
function renderStallPoster(canvas, options) {
  return new Promise(function (resolve, reject) {
    if (!canvas || typeof canvas.getContext !== 'function') {
      return reject(new Error('invalid_canvas_node'));
    }

    options = options || {};
    var stallName = options.stallName || '我的摊位';
    var stallCode = options.stallCode || '';
    var slogan = options.slogan || '手机扫码自助点单 · 极速结账免排队';

    var ctx = canvas.getContext('2d');
    if (!ctx) {
      return reject(new Error('canvas_context_unavailable'));
    }

    // fail-closed：qrUrl 必传 —— 无后端下发的真实入口 URL（未配置
    // CUSTOMER_QR_BASE_URL）时拒绝渲染，绝不本地拼占位域名/演示码二维码
    var qrUrl = options.qrUrl;
    if (!qrUrl) {
      return reject(new Error('qr_url_missing'));
    }

    var dpr = 2;
    try {
      var winInfo = (typeof wx !== 'undefined' && typeof wx.getWindowInfo === 'function')
        ? wx.getWindowInfo()
        : (typeof wx !== 'undefined' && typeof wx.getSystemInfoSync === 'function' ? wx.getSystemInfoSync() : null);
      if (winInfo && winInfo.pixelRatio) {
        dpr = Math.max(1, Math.min(3, Number(winInfo.pixelRatio) || 2));
      }
    } catch (e) {}

    var W = 750;
    var H = 1100;

    canvas.width = W * dpr;
    canvas.height = H * dpr;
    if (typeof ctx.setTransform === 'function') {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
    }
    ctx.scale(dpr, dpr);

    // 1. 全局底色：棚影灰绿底 (#eef1eb，v6 --canvas)
    ctx.fillStyle = '#eef1eb';
    ctx.fillRect(0, 0, W, H);

    // 2. 顶部招牌：石板价牌（v6 --slate-2 -> --slate）
    var grad = ctx.createLinearGradient(0, 0, 0, 240);
    grad.addColorStop(0, '#243228');
    grad.addColorStop(1, '#1e2b21');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, W, 240);

    // 招牌店名
    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 44px PingFang SC, sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(stallName, W / 2, 90);

    // 点单说明（不写「官方认证」「直采」等未经核实的资质与货源表述）
    ctx.fillStyle = '#f4c86a';
    ctx.font = 'bold 24px sans-serif';
    ctx.fillText('微信扫码点单 · 到摊付款取货', W / 2, 145);

    // 3. 中央白色大卡片
    ctx.fillStyle = '#ffffff';
    ctx.shadowColor = 'rgba(15, 40, 25, 0.08)';
    ctx.shadowBlur = 24;
    ctx.shadowOffsetY = 8;
    ctx.fillRect(50, 200, W - 100, 740);
    ctx.shadowColor = 'transparent'; // 重置阴影

    // 卡片内标题
    ctx.fillStyle = '#17201a';
    ctx.font = 'bold 36px PingFang SC, sans-serif';
    ctx.fillText('扫码选菜 · 到摊付款', W / 2, 275);

    // 4. 绘制标准 ISO/IEC 18004 二维码矩阵（高容错 H 级 + >=4 模块静区）
    var matrix = createQrMatrix(qrUrl, { minVersion: 2, ecLevel: 'H' });
    var qrBoxSize = 420;
    var startX = (W - qrBoxSize) / 2;
    var startY = 320;
    var quietModules = 4;
    var totalModules = matrix.length + quietModules * 2;
    var cellW = qrBoxSize / totalModules;
    var originX = startX + quietModules * cellW;
    var originY = startY + quietModules * cellW;

    // 显式纯白静区底框
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(startX, startY, qrBoxSize, qrBoxSize);

    ctx.fillStyle = '#17201a';
    for (var r = 0; r < matrix.length; r++) {
      for (var c = 0; c < matrix[r].length; c++) {
        if (matrix[r][c] === 1) {
          ctx.fillRect(originX + c * cellW, originY + r * cellW, cellW + 0.5, cellW + 0.5);
        }
      }
    }

    // 5. 二维码中心 Logo (白边保护环 + 千摊专属「摊」字圆徽，H 级 30% 容错安全覆盖)
    var cx = W / 2;
    var cy = startY + qrBoxSize / 2;
    ctx.fillStyle = '#ffffff';
    ctx.beginPath();
    ctx.arc(cx, cy, 35, 0, Math.PI * 2);
    ctx.fill();

    ctx.fillStyle = '#1b7a44';
    ctx.beginPath();
    ctx.arc(cx, cy, 32, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = '#ffffff';
    ctx.font = 'bold 30px Songti SC, serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('摊', cx, cy);
    ctx.textBaseline = 'alphabetic'; // 复位

    // 6. 二维码下方说明（无 stallCode 时不输出悬空「摊位代码：」）
    if (stallCode) {
      ctx.fillStyle = '#5e6862';
      ctx.font = '26px sans-serif';
      ctx.fillText('摊位代码：' + stallCode, W / 2, 790);
    }

    // 7. 支付品牌徽章行 (微信支付 / 支付宝 / 云闪付)
    ctx.fillStyle = '#17201a';
    ctx.font = 'bold 24px sans-serif';
    ctx.fillText('支持 微信支付 · 支付宝 · 银联云闪付', W / 2, 850);

    ctx.fillStyle = '#1b7a44';
    ctx.font = 'bold 26px sans-serif';
    ctx.fillText('💡 ' + slogan, W / 2, 905);

    // 8. 海报最底部千摊品牌标
    ctx.fillStyle = '#87918a';
    ctx.font = '22px sans-serif';
    ctx.fillText('千摊智脑 · 让天下没有难摆的菜摊', W / 2, 1020);

    // 导出临时图片
    if (typeof wx !== 'undefined' && typeof wx.canvasToTempFilePath === 'function') {
      wx.canvasToTempFilePath({
        canvas: canvas,
        destWidth: canvas.width,
        destHeight: canvas.height,
        success: function (res) { resolve(res.tempFilePath); },
        fail: function (err) { reject(err); }
      });
    } else {
      resolve('mock_poster_temp_path.png');
    }
  });
}

module.exports = {
  createQrMatrix: createQrMatrix,
  encodeQr: encodeQr,
  renderStallPoster: renderStallPoster
};
