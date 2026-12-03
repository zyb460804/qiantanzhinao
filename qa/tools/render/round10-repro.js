// round10-repro.js — 按现 pos.js onKeyboardInput 逻辑逐字模拟三序列
// 与 pages/pos/pos.js:1457-1514 同构：每键 parseFloat + money() 落数
function money(value) {
  var n = Number(value || 0);
  return Math.round((n + Number.EPSILON) * 100) / 100;
}

function makeSim(maxQty) {
  var state = { item: { quantity: 0, max_qty: maxQty, unit: '斤' }, justStarted: true };
  function input(char) {
    var currentStr = String(state.item.quantity || '');
    var newStr = '';
    if (state.justStarted) {
      newStr = char === '.' ? '0.' : char;
      state.justStarted = false;
    } else {
      if (char === '.' && currentStr.indexOf('.') >= 0) return;
      if (currentStr === '0' && char !== '.') currentStr = '';
      newStr = currentStr + char;
    }
    var num = parseFloat(newStr);
    if (!isNaN(num)) {
      if (num > Number(state.item.max_qty)) {
        num = Number(state.item.max_qty);
      }
      state.item.quantity = money(num);
    }
  }
  return { state: state, input: input };
}

var cases = [
  { name: '序列① 1→.→5（max=98.2）', keys: ['1', '.', '5'], max: 98.2, expect: 1.5 },
  { name: '序列② 清零后 0→.→5（max=99）', keys: ['0', '.', '5'], max: 99, expect: 0.5 },
  { name: '序列③ 清零后 .→5（max=99）', keys: ['.', '5'], max: 99, expect: 0.5 },
];

var allPass = true;
cases.forEach(function (c) {
  var sim = makeSim(c.max);
  // 序列②③的「清零」即初始 justStarted 态 + quantity 0，与真机 onKeyboardClear 后一致
  c.keys.forEach(function (k) { sim.input(k); });
  var got = sim.state.item.quantity;
  var pass = got === c.expect;
  if (!pass) allPass = false;
  console.log((pass ? 'PASS' : 'FAIL') + ' | ' + c.name + ' → 实际 ' + got + '，期望 ' + c.expect);
});
console.log(allPass ? 'ALL-PASS' : 'HAS-FAIL');
