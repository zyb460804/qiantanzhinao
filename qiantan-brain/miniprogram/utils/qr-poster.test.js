const { describe, it } = require('node:test');
const assert = require('node:assert');
const qrPoster = require('./qr-poster');

// ── 独立纯 JS ISO/IEC 18004 QR 矩阵校验器与 RS 伴随式/UTF-8 解码器 ──

const ECC_PER_BLOCK = [
  [-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
  [-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28],
  [-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
  [-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30]
];

const NUM_BLOCKS = [
  [-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25],
  [-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49],
  [-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68],
  [-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81]
];

const FORMAT_EC_MAP = { 1: 0, 0: 1, 3: 2, 2: 3 }; // format bits -> EC index (L=0,M=1,Q=2,H=3)
const EC_NAMES = ['L', 'M', 'Q', 'H'];

function gfMul(x, y) {
  let z = 0;
  for (let i = 7; i >= 0; i--) {
    z = (z << 1) ^ ((z >>> 7) * 0x11D);
    z ^= ((y >>> i) & 1) * x;
  }
  return z;
}

function gfPow2(exp) {
  let r = 1;
  for (let i = 0; i < exp; i++) {
    r = gfMul(r, 2);
  }
  return r;
}

function alignmentPositions(version) {
  if (version === 1) return [];
  const size = 4 * version + 17;
  const n = Math.floor(version / 7) + 2;
  const step = (version === 32) ? 26 : 2 * Math.ceil((4 * version + 4) / (2 * n - 2));
  const res = [6];
  for (let pos = size - 7; res.length < n; pos -= step) {
    res.splice(1, 0, pos);
  }
  return res;
}

function bchRemainder(val, poly, dataBits, totalBits) {
  let rem = val;
  for (let i = totalBits - 1; i >= totalBits - dataBits; i--) {
    if ((rem >>> i) & 1) {
      rem ^= (poly << (i - (totalBits - dataBits)));
    }
  }
  return rem;
}

function maskPredicate(mask, r, c) {
  if (mask === 0) return ((r + c) % 2) === 0;
  if (mask === 1) return (r % 2) === 0;
  if (mask === 2) return (c % 3) === 0;
  if (mask === 3) return ((r + c) % 3) === 0;
  if (mask === 4) return ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0;
  if (mask === 5) return ((r * c) % 2 + (r * c) % 3) === 0;
  if (mask === 6) return (((r * c) % 2 + (r * c) % 3) % 2) === 0;
  return (((r + c) % 2 + (r * c) % 3) % 2) === 0;
}

function decodeAndVerifyQrMatrix(matrix) {
  assert.ok(Array.isArray(matrix) && matrix.length >= 21);
  const size = matrix.length;
  assert.strictEqual((size - 17) % 4, 0, `Invalid QR size ${size}`);
  const version = (size - 17) / 4;
  assert.ok(version >= 1 && version <= 40, `Version ${version} out of range`);

  for (let r = 0; r < size; r++) {
    assert.strictEqual(matrix[r].length, size);
    for (let c = 0; c < size; c++) {
      assert.ok(matrix[r][c] === 0 || matrix[r][c] === 1);
    }
  }

  // 1. Verify 3 finder patterns + 1-module white separators
  const isFunc = Array.from({ length: size }, () => Array(size).fill(false));
  function verifyFinderAndSeparator(top, left) {
    for (let dy = -1; dy <= 7; dy++) {
      for (let dx = -1; dx <= 7; dx++) {
        const yy = top + dy;
        const xx = left + dx;
        if (yy >= 0 && yy < size && xx >= 0 && xx < size) {
          const dist = Math.max(Math.abs(dx - 3), Math.abs(dy - 3));
          const expected = (dist !== 2 && dist !== 4) ? 1 : 0;
          assert.strictEqual(matrix[yy][xx], expected, `Finder/separator mismatch at (${yy},${xx})`);
          isFunc[yy][xx] = true;
        }
      }
    }
  }
  verifyFinderAndSeparator(0, 0);
  verifyFinderAndSeparator(0, size - 7);
  verifyFinderAndSeparator(size - 7, 0);

  // 2. Verify timing patterns (row 6 and col 6, between finder separators)
  for (let k = 8; k < size - 8; k++) {
    const exp = (k % 2 === 0) ? 1 : 0;
    assert.strictEqual(matrix[6][k], exp, `Timing row 6 mismatch at ${k}`);
    assert.strictEqual(matrix[k][6], exp, `Timing col 6 mismatch at ${k}`);
    isFunc[6][k] = true;
    isFunc[k][6] = true;
  }

  // 3. Verify dark module (4*V + 9, 8)
  assert.strictEqual(matrix[4 * version + 9][8], 1, 'Dark module must be 1');
  isFunc[4 * version + 9][8] = true;

  // 4. Verify alignment patterns (V >= 2)
  const alignPos = alignmentPositions(version);
  for (let i = 0; i < alignPos.length; i++) {
    for (let j = 0; j < alignPos.length; j++) {
      if ((i === 0 && j === 0) || (i === 0 && j === alignPos.length - 1) || (i === alignPos.length - 1 && j === 0)) {
        continue;
      }
      const cy = alignPos[i];
      const cx = alignPos[j];
      for (let dy = -2; dy <= 2; dy++) {
        for (let dx = -2; dx <= 2; dx++) {
          const exp = (Math.max(Math.abs(dx), Math.abs(dy)) !== 1) ? 1 : 0;
          assert.strictEqual(matrix[cy + dy][cx + dx], exp, `Alignment mismatch at (${cy + dy},${cx + dx})`);
          isFunc[cy + dy][cx + dx] = true;
        }
      }
    }
  }

  // 5. Verify version info (V >= 7)
  if (version >= 7) {
    let verA = 0;
    let verB = 0;
    for (let j = 0; j < 18; j++) {
      const a = size - 11 + (j % 3);
      const b = Math.floor(j / 3);
      verA |= (matrix[a][b] << j);
      verB |= (matrix[b][a] << j);
      isFunc[a][b] = true;
      isFunc[b][a] = true;
    }
    assert.strictEqual(verA, verB, 'Both version info blocks must match');
    assert.strictEqual(bchRemainder(verA, 0x1F25, 6, 18), 0, 'Version BCH(18,6) remainder must be 0');
    assert.strictEqual(verA >>> 12, version, 'Decoded version bits must match symbol version');
  }

  // 6. Verify format info (both 15-bit copies)
  let fmt1 = 0;
  for (let i = 0; i <= 5; i++) { fmt1 |= (matrix[i][8] << i); isFunc[i][8] = true; }
  fmt1 |= (matrix[7][8] << 6); isFunc[7][8] = true;
  fmt1 |= (matrix[8][8] << 7); isFunc[8][8] = true;
  fmt1 |= (matrix[8][7] << 8); isFunc[8][7] = true;
  for (let i = 9; i < 15; i++) { fmt1 |= (matrix[8][14 - i] << i); isFunc[8][14 - i] = true; }

  let fmt2 = 0;
  for (let i = 0; i < 8; i++) { fmt2 |= (matrix[8][size - 1 - i] << i); isFunc[8][size - 1 - i] = true; }
  for (let i = 8; i < 15; i++) { fmt2 |= (matrix[size - 15 + i][8] << i); isFunc[size - 15 + i][8] = true; }

  assert.strictEqual(fmt1, fmt2, 'Both format info copies must match');
  const unmaskedFmt = fmt1 ^ 0x5412;
  assert.strictEqual(bchRemainder(unmaskedFmt, 0x537, 5, 15), 0, 'Format BCH(15,5) remainder must be 0');
  const fmtData = unmaskedFmt >>> 10;
  const ecIdx = FORMAT_EC_MAP[(fmtData >>> 3) & 3];
  const mask = fmtData & 7;

  // 7. Read & unmask data/ECC bits in zigzag order
  const bits = [];
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    const upward = ((right + 1) & 2) === 0;
    for (let vert = 0; vert < size; vert++) {
      const r = upward ? (size - 1 - vert) : vert;
      for (let dx = 0; dx < 2; dx++) {
        const c = right - dx;
        if (!isFunc[r][c]) {
          const bit = matrix[r][c] ^ (maskPredicate(mask, r, c) ? 1 : 0);
          bits.push(bit);
        }
      }
    }
  }

  const rAlign = (version === 1) ? 0 : (Math.floor(version / 7) + 2);
  const rawModules = (16 * version + 128) * version + 64
    - (version < 2 ? 0 : (25 * rAlign - 10) * rAlign - 55)
    - (version < 7 ? 0 : 36);
  const totalCw = Math.floor(rawModules / 8);
  assert.strictEqual(bits.length, rawModules, 'Non-function module count must equal rawModules');

  const codewords = [];
  for (let i = 0; i < totalCw; i++) {
    let cw = 0;
    for (let b = 0; b < 8; b++) {
      cw = (cw << 1) | bits[i * 8 + b];
    }
    codewords.push(cw);
  }

  // 8. De-interleave blocks & verify Reed-Solomon syndromes = 0
  const numBlocks = NUM_BLOCKS[ecIdx][version];
  const blockEccLen = ECC_PER_BLOCK[ecIdx][version];
  const numShortBlocks = numBlocks - (totalCw % numBlocks);
  const shortBlockLen = Math.floor(totalCw / numBlocks);

  const blocks = Array.from({ length: numBlocks }, (_, bi) => ({
    dataLen: shortBlockLen - blockEccLen + (bi < numShortBlocks ? 0 : 1),
    data: [],
    ecc: []
  }));

  let pos = 0;
  const maxDataLen = blocks[blocks.length - 1].dataLen;
  for (let di = 0; di < maxDataLen; di++) {
    for (let bi = 0; bi < numBlocks; bi++) {
      if (di < blocks[bi].dataLen) {
        blocks[bi].data.push(codewords[pos++]);
      }
    }
  }
  for (let ei = 0; ei < blockEccLen; ei++) {
    for (let bi = 0; bi < numBlocks; bi++) {
      blocks[bi].ecc.push(codewords[pos++]);
    }
  }
  assert.strictEqual(pos, totalCw, 'All codewords must be consumed');

  const dataStream = [];
  for (let bi = 0; bi < numBlocks; bi++) {
    const poly = blocks[bi].data.concat(blocks[bi].ecc);
    // Syndrome check: evaluate codeword polynomial at alpha^0 .. alpha^(blockEccLen-1)
    for (let s = 0; s < blockEccLen; s++) {
      const root = gfPow2(s);
      let evalVal = 0;
      for (let k = 0; k < poly.length; k++) {
        evalVal = gfMul(evalVal, root) ^ poly[k];
      }
      assert.strictEqual(evalVal, 0, `RS syndrome failed for block ${bi} root alpha^${s}`);
    }
    dataStream.push(...blocks[bi].data);
  }

  // 9. Decode Byte mode bitstream & verify pad codewords
  const dataBits = [];
  for (const cw of dataStream) {
    for (let b = 7; b >= 0; b--) {
      dataBits.push((cw >>> b) & 1);
    }
  }
  let ptr = 0;
  const readBits = (n) => {
    let v = 0;
    for (let i = 0; i < n; i++) v = (v << 1) | dataBits[ptr++];
    return v;
  };
  const mode = readBits(4);
  assert.strictEqual(mode, 0x4, 'Must use Byte mode (0100)');
  const ccBits = version <= 9 ? 8 : 16;
  const byteCount = readBits(ccBits);
  const payload = [];
  for (let i = 0; i < byteCount; i++) {
    payload.push(readBits(8));
  }
  // Terminator up to 4 zero bits
  const remBits = Math.min(4, dataBits.length - ptr);
  for (let i = 0; i < remBits; i++) {
    assert.strictEqual(dataBits[ptr++], 0, 'Terminator bit must be 0');
  }
  // Byte-alignment padding
  while (ptr % 8 !== 0) {
    assert.strictEqual(dataBits[ptr++], 0, 'Byte-alignment pad bit must be 0');
  }
  // Alternating 0xEC / 0x11 pad codewords
  let padIdx = 0;
  while (ptr + 8 <= dataBits.length) {
    const padByte = readBits(8);
    assert.strictEqual(padByte, (padIdx % 2 === 0) ? 0xEC : 0x11, 'Pad codeword must alternate 0xEC/0x11');
    padIdx++;
  }

  return {
    version,
    size,
    ecLevel: EC_NAMES[ecIdx],
    mask,
    text: Buffer.from(payload).toString('utf8'),
    blocks,
    blockEccLen,
    isFunc
  };
}

describe('qr-poster · ISO/IEC 18004 pure-JS QR encoder & round-trip decoder', () => {
  it('generates a 25x25 Version 2 matrix for empty, undefined, and <=26-byte inputs', () => {
    for (const input of ['', undefined, 'test', 'alignment-check']) {
      const matrix = qrPoster.createQrMatrix(input);
      assert.strictEqual(matrix.length, 25);
      const decoded = decodeAndVerifyQrMatrix(matrix);
      assert.strictEqual(decoded.version, 2);
      assert.strictEqual(decoded.text, input === undefined ? '' : input);
    }
  });

  it('auto-upgrades versions cleanly and decodes short/medium/V7+/V10+ URLs losslessly', () => {
    const urls = [
      'https://qiantan.app/c?code=QT-001', // 34 bytes -> V3
      'https://api.qiantan.cn/h5/order?code=STALL_9F2A8C10', // 51 bytes
      'https://qiantan.app/customer/checkout?stall=QT-DEMO-001&source=wechat_qr&mode=express_cashier_v5&timestamp=1731063600', // 117 bytes -> V6/V7+
      'https://qiantan.app/customer/order?' + 'item=fresh_spinach_box&'.repeat(14) + 'end=1' // >320 bytes -> V10+ (16-bit char count)
    ];

    let sawV7Plus = false;
    let sawV10Plus = false;
    for (const url of urls) {
      const matrix = qrPoster.createQrMatrix(url);
      const decoded = decodeAndVerifyQrMatrix(matrix);
      assert.strictEqual(decoded.text, url, `Round-trip failed for length ${url.length}`);
      if (decoded.version >= 7) sawV7Plus = true;
      if (decoded.version >= 10) sawV10Plus = true;
    }
    assert.strictEqual(sawV7Plus, true, 'Must exercise Version >= 7 BCH(18,6) version info');
    assert.strictEqual(sawV10Plus, true, 'Must exercise Version >= 10 16-bit byte count');
  });

  it('encodes multi-byte Chinese, emoji, and surrogate pairs accurately in UTF-8', () => {
    const samples = [
      '中文摊位·生鲜果蔬·¥99.99',
      '🍉🍓🍍🥦🥕💰✨🚀🔥💯🎉🏪🥟🥬🍎',
      'https://qiantan.app/c?stall=老张菜摊🥬&promo=晚市8折'
    ];
    for (const s of samples) {
      const matrix = qrPoster.createQrMatrix(s);
      const decoded = decodeAndVerifyQrMatrix(matrix);
      assert.strictEqual(decoded.text, s);
    }
  });

  it('supports all 4 ISO error correction levels (L, M, Q, H)', () => {
    const payload = 'https://qiantan.app/c?code=EC-TEST-2026';
    for (const ecLevel of ['L', 'M', 'Q', 'H']) {
      const matrix = qrPoster.createQrMatrix(payload, { minVersion: 2, ecLevel });
      const decoded = decodeAndVerifyQrMatrix(matrix);
      assert.strictEqual(decoded.ecLevel, ecLevel);
      assert.strictEqual(decoded.text, payload);
    }
  });

  it('is deterministic: same input produces identical matrix', () => {
    const m1 = qrPoster.createQrMatrix('https://qiantan.app/c?code=QT-DEMO');
    const m2 = qrPoster.createQrMatrix('https://qiantan.app/c?code=QT-DEMO');
    assert.deepStrictEqual(m1, m2);
  });

  it('throws RangeError when payload exceeds Version 40 capacity', () => {
    const oversized = 'X'.repeat(3000);
    assert.throws(() => qrPoster.createQrMatrix(oversized), /qr_data_too_long/);
  });

  it('keeps center logo occlusion within EC-H Reed-Solomon recovery budget', () => {
    const qrUrl = 'https://api.qiantan.cn/h5/order?code=STALL_9F2A8C10';
    const matrix = qrPoster.createQrMatrix(qrUrl, { minVersion: 2, ecLevel: 'H' });
    const decoded = decodeAndVerifyQrMatrix(matrix);
    assert.strictEqual(decoded.ecLevel, 'H');

    // Simulate center '摊' logo + white halo (r=35 in 420px box with 4-module quiet zone)
    const size = matrix.length;
    const totalModules = size + 8;
    const cellW = 420 / totalModules;
    const radiusModules = 35 / cellW;
    const center = (size - 1) / 2;

    // Map each non-function bit index to its (row, col)
    const bitCoords = [];
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      const upward = ((right + 1) & 2) === 0;
      for (let vert = 0; vert < size; vert++) {
        const r = upward ? (size - 1 - vert) : vert;
        for (let dx = 0; dx < 2; dx++) {
          const c = right - dx;
          if (!decoded.isFunc[r][c]) {
            bitCoords.push([r, c]);
          }
        }
      }
    }

    const totalCw = decoded.blocks.reduce((acc, b) => acc + b.data.length + b.ecc.length, 0);
    const corruptedCw = new Set();
    for (let cwIdx = 0; cwIdx < totalCw; cwIdx++) {
      for (let b = 0; b < 8; b++) {
        const [r, c] = bitCoords[cwIdx * 8 + b];
        const dist = Math.hypot(r - center, c - center);
        if (dist <= radiusModules) {
          corruptedCw.add(cwIdx);
          break;
        }
      }
    }

    // Check errors per RS block <= floor(blockEccLen / 2)
    const numBlocks = decoded.blocks.length;
    const blockCwErrors = Array(numBlocks).fill(0);
    let pos = 0;
    const maxDataLen = decoded.blocks[numBlocks - 1].dataLen;
    for (let di = 0; di < maxDataLen; di++) {
      for (let bi = 0; bi < numBlocks; bi++) {
        if (di < decoded.blocks[bi].dataLen) {
          if (corruptedCw.has(pos)) blockCwErrors[bi]++;
          pos++;
        }
      }
    }
    for (let ei = 0; ei < decoded.blockEccLen; ei++) {
      for (let bi = 0; bi < numBlocks; bi++) {
        if (corruptedCw.has(pos)) blockCwErrors[bi]++;
        pos++;
      }
    }

    const maxCorrectable = Math.floor(decoded.blockEccLen / 2);
    for (let bi = 0; bi < numBlocks; bi++) {
      assert.ok(
        blockCwErrors[bi] <= maxCorrectable,
        `RS block ${bi} has ${blockCwErrors[bi]} occluded codewords, exceeds EC-H budget ${maxCorrectable}`
      );
    }
  });
});

describe('qr-poster · renderStallPoster canvas drawing pipeline', () => {
  it('rejects when canvas node is missing or invalid', async () => {
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster(null); },
      /invalid_canvas_node/
    );
  });

  it('rejects when qrUrl is missing (fail-closed: 不编占位域名/演示码)', async () => {
    const mockCanvas = { getContext: () => ({}) };
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster(mockCanvas, { stallCode: 'QT-888' }); },
      /qr_url_missing/
    );
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster(mockCanvas, { qrUrl: '' }); },
      /qr_url_missing/
    );
  });

  it('draws poster components with quiet zone, white halo, destWidth/destHeight, and omits empty stallCode', async () => {
    const drawn = [];
    const mockCtx = {
      fillStyle: '',
      font: '',
      textAlign: '',
      textBaseline: '',
      shadowColor: '',
      shadowBlur: 0,
      shadowOffsetY: 0,
      fillRect: (x, y, w, h) => { drawn.push({ op: 'fillRect', fillStyle: mockCtx.fillStyle, x, y, w, h }); },
      fillText: (text, x, y) => { drawn.push({ op: 'fillText', text, x, y }); },
      createLinearGradient: () => ({ addColorStop: () => {} }),
      beginPath: () => {},
      arc: (x, y, r) => { drawn.push({ op: 'arc', fillStyle: mockCtx.fillStyle, x, y, r }); },
      fill: () => {},
      setTransform: (a, b, c, d, e, f) => { drawn.push({ op: 'setTransform', args: [a, b, c, d, e, f] }); },
      scale: () => {},
    };

    const mockCanvas = {
      width: 0,
      height: 0,
      getContext: (type) => (type === '2d' ? mockCtx : null),
    };

    let exportOpts = null;
    global.wx = {
      getWindowInfo: () => ({ pixelRatio: 2 }),
      canvasToTempFilePath: (opts) => {
        exportOpts = opts;
        opts.success({ tempFilePath: 'tmp/stall_poster_123.png' });
      },
    };

    const path = await qrPoster.renderStallPoster(mockCanvas, {
      stallName: '晨光新鲜果蔬',
      stallCode: 'QT-888',
      qrUrl: 'https://host.example/c?code=QT-888',
      slogan: '扫码自助点单'
    });

    assert.strictEqual(path, 'tmp/stall_poster_123.png');
    assert.strictEqual(exportOpts.destWidth, 750 * 2);
    assert.strictEqual(exportOpts.destHeight, 1100 * 2);
    assert.ok(drawn.some((d) => d.op === 'setTransform'));
    assert.ok(drawn.some((d) => d.op === 'arc' && d.r === 35 && d.fillStyle === '#ffffff'));
    assert.ok(drawn.some((d) => d.op === 'arc' && d.r === 32 && d.fillStyle === '#1b7a44'));
    assert.ok(drawn.some((d) => d.op === 'fillText' && d.text === '晨光新鲜果蔬'));
    assert.ok(drawn.some((d) => d.op === 'fillText' && d.text.includes('QT-888')));
    assert.ok(drawn.some((d) => d.op === 'fillText' && d.text === '摊'));

    // Empty stallCode must NOT draw dangling '摊位代码：'
    drawn.length = 0;
    await qrPoster.renderStallPoster(mockCanvas, {
      stallName: '晨光新鲜果蔬',
      stallCode: '',
      qrUrl: 'https://host.example/c?code=QT-888',
    });
    assert.strictEqual(drawn.some((d) => d.op === 'fillText' && d.text.includes('摊位代码：')), false);
  });
});
