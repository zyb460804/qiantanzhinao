// round10-verify.js — 按修复后 pos.js onKeyboardInput/Delete 逻辑逐字模拟
// 三条原始复现序列 + 回归用例（整数连输 / 重复点号 / 超限钳顶 / 回退链 /
// 外部改数后自愈）
function money(value) {
  var n = Number(value || 0);
  return Math.round((n + Number.EPSILON) * 100) / 100;
}

function makeSim(maxQty, initQty) {
  var state = {
    item: { quantity: initQty || 0, max_qty: maxQty, unit: '斤' },
    justStarted: true,
    keyBuffer: '',
    clamped: false,
  };

  function input(char) {
    var buffer;
    if (state.justStarted) {
      buffer = char === '.' ? '0.' : char; // 首键直接落位，不走追加链
      state.justStarted = false;
    } else {
      buffer = state.keyBuffer || String(state.item.quantity || '');
      if (char === '.') {
        if (buffer.indexOf('.') >= 0) return;
        buffer = buffer + '.';
      } else if (buffer === '0') {
        buffer = char;
      } else {
        buffer = buffer + char;
      }
    }
    state.keyBuffer = buffer;

    var num = parseFloat(buffer);
    if (!isNaN(num)) {
      if (num > Number(state.item.max_qty)) {
        num = Number(state.item.max_qty);
        state.clamped = true;
        state.keyBuffer = String(num);
      }
      state.item.quantity = money(num);
    }
  }

  function del() {
    var buffer = state.justStarted ? '' : (state.keyBuffer || String(state.item.quantity || ''));
    state.justStarted = false;
    buffer = buffer.slice(0, -1);
    state.keyBuffer = buffer;
    var num = parseFloat(buffer);
    state.item.quantity = isNaN(num) ? 0 : money(num);
    if (!buffer) state.justStarted = true;
  }

  function clear() {
    state.item.quantity = 0;
    state.justStarted = true;
    state.keyBuffer = '';
  }

  return { state: state, input: input, del: del, clear: clear };
}

var cases = [
  // ── 原三条复现序列（round10-keyboard-decimal.js 全 FAIL 的场景）──
  { name: '原序列① 1→.→5（max=98.2）', keys: ['1', '.', '5'], max: 98.2, init: 0, expect: 1.5 },
  { name: '原序列② clear→0→.→5（max=99）', keys: ['0', '.', '5'], max: 99, init: 0, clear: true, expect: 0.5 },
  { name: '原序列③ clear→.→5（max=99）', keys: ['.'], tailKeys: ['5'], max: 99, init: 0, clear: true, expect: 0.5 },
  // ── 回归：整数路径（250 超过 max=99，钳顶为 99 与真机原行为一致）──
  { name: '整数连输 2→5→0（max=99）→ 钳顶 99', keys: ['2', '5', '0'], max: 99, init: 0, expect: 99, wantClamped: true },
  { name: '整数 2→5（max=99）', keys: ['2', '5'], max: 99, init: 0, expect: 25 },
  { name: '前导零剥离 0→3（max=99）', keys: ['0', '3'], max: 99, init: 0, expect: 3 },
  // ── 重复点号忽略 ──
  { name: '重复点号 1→.→.→5（max=99）', keys: ['1', '.', '.', '5'], max: 99, init: 0, expect: 1.5 },
  // ── 超限钳顶 ──
  { name: '钳顶 9→9→9（max=98.2）→98.2', keys: ['9', '9', '9'], max: 98.2, init: 0, expect: 98.2, wantClamped: true },
  // ── 回退链：1.5 回退（缓冲留 '1.'）再补 2 → 1.2 ──
  { name: '回退链 1→.→5→del→2（max=99）', keys: ['1', '.', '5'], dels: 1, tailKeys: ['2'], max: 99, init: 0, expect: 1.2 },
  // ── 回退清空后重新起输 ──
  { name: '回退至空 5→del→del→3（max=99）', keys: ['5'], dels: 2, tailKeys: ['3'], max: 99, init: 0, expect: 3 },
  // ── 外部改数自愈（editQty 改成 3 后直接按 4 → 34）──
  { name: '外部改数后直接按键（max=99）', keys: [], externalQty: 3, tailKeys: ['4'], max: 99, init: 0, expect: 34 },
];

var allPass = true;
cases.forEach(function (c) {
  var sim = makeSim(c.max, c.init);
  if (c.clear) sim.clear();
  if (c.externalQty != null) { sim.state.item.quantity = c.externalQty; sim.state.justStarted = false; sim.state.keyBuffer = ''; }
  (c.keys || []).forEach(function (k) { sim.input(k); });
  for (var i = 0; i < (c.dels || 0); i++) sim.del();
  (c.tailKeys || []).forEach(function (k) { sim.input(k); });
  var got = sim.state.item.quantity;
  var pass = got === c.expect && (c.wantClamped === undefined || sim.state.clamped === c.wantClamped);
  if (!pass) allPass = false;
  console.log((pass ? 'PASS' : 'FAIL') + ' | ' + c.name + ' → 实际 ' + got + '，期望 ' + c.expect +
    (c.wantClamped !== undefined ? '，clamped=' + sim.state.clamped : ''));
});
console.log(allPass ? 'ALL-PASS' : 'HAS-FAIL');
