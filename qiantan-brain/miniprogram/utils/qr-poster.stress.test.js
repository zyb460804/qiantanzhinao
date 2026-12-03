/**
 * qr-poster.stress.test.js
 * Adversarial stress harness for Pure-JS Offline QR Engine (Feature 2)
 */

const { describe, it } = require('node:test');
const assert = require('node:assert');
const qrPoster = require('./qr-poster');

describe('qr-poster adversarial stress · createQrMatrix', () => {

  // Helper to validate complete finder pattern (7x7) at (startX, startY)
  function assertFinderPattern(matrix, startX, startY, label) {
    for (let r = 0; r < 7; r++) {
      for (let c = 0; c < 7; c++) {
        const row = startY + r;
        const col = startX + c;
        const val = matrix[row][col];
        const isBorder = (r === 0 || r === 6 || c === 0 || c === 6);
        const isCenter = (r >= 2 && r <= 4 && c >= 2 && c <= 4);
        const expected = (isBorder || isCenter) ? 1 : 0;
        assert.strictEqual(
          val,
          expected,
          `Finder [${label}] mismatch at relative (${r},${c}) -> absolute (${row},${col}): expected ${expected}, got ${val}`
        );
      }
    }
  }

  // Helper to validate timing lines on row 6 and column 6
  function assertTimingLines(matrix, size) {
    for (let k = 8; k < size - 8; k++) {
      const expected = (k % 2 === 0) ? 1 : 0;
      assert.strictEqual(
        matrix[6][k],
        expected,
        `Timing line row 6 mismatch at col ${k}: expected ${expected}, got ${matrix[6][k]}`
      );
      assert.strictEqual(
        matrix[k][6],
        expected,
        `Timing line col 6 mismatch at row ${k}: expected ${expected}, got ${matrix[k][6]}`
      );
    }
  }

  // Helper to validate genuine ISO/IEC 18004 matrix integrity (4*V + 17, strictly 0 or 1)
  function assertMatrixIntegrity(matrix, expectedSize = null) {
    assert.ok(Array.isArray(matrix), 'Matrix must be an array');
    const size = matrix.length;
    assert.ok(size >= 21 && (size - 17) % 4 === 0, `Matrix size ${size} must satisfy 4*V + 17`);
    if (expectedSize !== null) {
      assert.strictEqual(size, expectedSize, `Matrix row count must be ${expectedSize}`);
    }
    for (let r = 0; r < size; r++) {
      const row = matrix[r];
      assert.ok(Array.isArray(row), `Row ${r} must be an array`);
      assert.strictEqual(row.length, size, `Row ${r} column count must be ${size}`);
      for (let c = 0; c < row.length; c++) {
        const val = row[c];
        assert.ok(val === 0 || val === 1, `Cell (${r},${c}) must be strictly 0 or 1, got: ${val}`);
      }
    }
    // Check 3 finder patterns:
    // (0,0) Top-Left
    // (size-7,0) Top-Right
    // (0,size-7) Bottom-Left
    assertFinderPattern(matrix, 0, 0, 'Top-Left (0,0)');
    assertFinderPattern(matrix, size - 7, 0, `Top-Right (${size - 7},0)`);
    assertFinderPattern(matrix, 0, size - 7, `Bottom-Left (0,${size - 7})`);
    // Check timing lines
    assertTimingLines(matrix, size);
    // Check dark module (size - 8, 8)
    assert.strictEqual(matrix[size - 8][8], 1, 'Dark module must be 1');
  }

  it('handles empty string text correctly', () => {
    const matrix = qrPoster.createQrMatrix('');
    assertMatrixIntegrity(matrix, 25);
  });

  it('handles Unicode emoji text correctly', () => {
    const emojis = '🍉🍓🍍🥦🥕💰✨🚀🔥💯🎉🏪🥟🥬🍎';
    const matrix = qrPoster.createQrMatrix(emojis);
    assertMatrixIntegrity(matrix);
    assert.ok(matrix.length >= 29, '60 UTF-8 bytes cannot fit in Version 2 (25x25)');
  });

  it('handles 100-character long URL correctly', () => {
    const longUrl = 'https://qiantan.app/customer/checkout?stall=QT-DEMO-001&source=wechat_qr&mode=express_cashier_v5&timestamp=1731063600';
    assert.ok(longUrl.length >= 100, `URL length is ${longUrl.length}, which is >= 100`);
    const matrix = qrPoster.createQrMatrix(longUrl);
    assertMatrixIntegrity(matrix);
    assert.ok(matrix.length >= 41, '117-byte URL requires Version >= 6 (>= 41x41)');
  });

  it('handles exact 100-character string boundary', () => {
    const exact100 = 'A'.repeat(100);
    assert.strictEqual(exact100.length, 100);
    const matrix = qrPoster.createQrMatrix(exact100);
    assertMatrixIntegrity(matrix);
    assert.ok(matrix.length >= 37, '100-byte payload requires Version >= 5 (>= 37x37)');
  });

  it('handles diverse adversarial text inputs without corrupting matrix', () => {
    const testCases = [
      null,
      undefined,
      123456789,
      0,
      false,
      true,
      '<script>alert("xss")</script>',
      'SELECT * FROM stalls WHERE id = 1; DROP TABLE stalls;--',
      '\x00\x01\x02\x03\t\r\n\x1b',
      '中文测试·生鲜果蔬·特价出清·¥99.99',
      'https://sub.domain.com/path/to/resource?query=1&arr[]=a&arr[]=b#fragment',
      ' '.repeat(200),
      '🌟'.repeat(50),
    ];

    for (const input of testCases) {
      const matrix = qrPoster.createQrMatrix(input);
      assertMatrixIntegrity(matrix);
    }
  });

  it('preserves alignment pattern at (18,18) for Version 2 (25x25)', () => {
    const matrix = qrPoster.createQrMatrix('alignment-check');
    const ax = 18;
    const ay = 18;
    // 5x5 alignment box: rows 16..20, cols 16..20
    for (let ar = -2; ar <= 2; ar++) {
      for (let ac = -2; ac <= 2; ac++) {
        const val = matrix[ay + ar][ax + ac];
        const isEdge = (Math.abs(ar) === 2 || Math.abs(ac) === 2);
        const isDot = (ar === 0 && ac === 0);
        const expected = (isEdge || isDot) ? 1 : 0;
        assert.strictEqual(
          val,
          expected,
          `Alignment pattern mismatch at (${ay + ar}, ${ax + ac})`
        );
      }
    }
  });
});

describe('qr-poster adversarial stress · renderStallPoster', () => {
  function createMockCanvas(failGetContext = false) {
    const ops = [];
    const mockCtx = {
      fillStyle: '',
      font: '',
      textAlign: '',
      textBaseline: '',
      shadowColor: '',
      shadowBlur: 0,
      shadowOffsetY: 0,
      fillRect: (x, y, w, h) => { ops.push({ op: 'fillRect', x, y, w, h }); },
      fillText: (text, x, y) => { ops.push({ op: 'fillText', text, x, y }); },
      createLinearGradient: () => ({ addColorStop: () => {} }),
      beginPath: () => { ops.push({ op: 'beginPath' }); },
      arc: (x, y, r) => { ops.push({ op: 'arc', x, y, r }); },
      fill: () => { ops.push({ op: 'fill' }); },
      scale: () => {},
    };
    return {
      width: 0,
      height: 0,
      getContext: (type) => (failGetContext ? null : (type === '2d' ? mockCtx : null)),
      ops: ops,
    };
  }

  it('rejects with invalid_canvas_node when canvas is null or getContext is missing', async () => {
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster(null); },
      /invalid_canvas_node/
    );
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster({}); },
      /invalid_canvas_node/
    );
  });

  it('handles scenario where canvas.getContext returns null (context acquisition failure)', async () => {
    const badCanvas = createMockCanvas(true);
    await assert.rejects(
      async () => { await qrPoster.renderStallPoster(badCanvas); },
      /canvas_context_unavailable/
    );
  });

  it('handles extreme options with long strings and emojis gracefully', async () => {
    const mockCanvas = createMockCanvas();
    global.wx = {
      getSystemInfoSync: () => ({ pixelRatio: 3 }),
      canvasToTempFilePath: ({ success }) => {
        success({ tempFilePath: 'tmp/adversarial_poster.png' });
      },
    };

    const res = await qrPoster.renderStallPoster(mockCanvas, {
      stallName: '超级无敌长长长长长长长长长长长长长长长长长长长长长长长长长的摊位名🍉🔥',
      stallCode: 'QT-SUPER-LONG-CODE-1234567890-ABCDEFGHIJKLMN',
      qrUrl: 'https://host.example/c?code=QT-SUPER-LONG-CODE-1234567890-ABCDEFGHIJKLMN',
      slogan: '🚀 极速买单！支持各种姿势结账！'
    });

    assert.strictEqual(res, 'tmp/adversarial_poster.png');
    assert.strictEqual(mockCanvas.width, 750 * 3);
    assert.strictEqual(mockCanvas.height, 1100 * 3);
    assert.ok(mockCanvas.ops.some(op => op.op === 'fillText' && op.text.includes('超级无敌长')));
    assert.ok(mockCanvas.ops.some(op => op.op === 'fillText' && op.text.includes('QT-SUPER-LONG')));
  });

  it('handles export failure from wx.canvasToTempFilePath', async () => {
    const mockCanvas = createMockCanvas();
    global.wx = {
      getSystemInfoSync: () => ({ pixelRatio: 2 }),
      canvasToTempFilePath: ({ fail }) => {
        fail(new Error('canvas_export_memory_exceeded'));
      },
    };

    await assert.rejects(
      async () => {
        await qrPoster.renderStallPoster(mockCanvas, {
          stallCode: 'QT-001',
          qrUrl: 'https://host.example/c?code=QT-001',
        });
      },
      /canvas_export_memory_exceeded/
    );
  });
});
