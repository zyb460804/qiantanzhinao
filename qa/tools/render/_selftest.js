'use strict';
/* 临时自检脚本（验证后会删除）：覆盖 esm.js 各语法形态 + runtime.js 真实 loader 集成 */
const fs = require('fs');
const path = require('path');
const esm = require('./esm');
const rt = require('./runtime');

let pass = 0, fail = 0;
function ok(name, cond, extra) {
  if (cond) pass++;
  else { fail++; console.log('  [FAIL] ' + name + (extra ? '  ' + extra : '')); }
}
function section(t) { console.log('\n== ' + t + ' =='); }

/* 执行转译后的 CommonJS 代码片段，返回 { exports, calls } */
function run(code, deps) {
  const calls = [];
  const mod = { exports: {} };
  const req = (s) => { calls.push(s); return Object.prototype.hasOwnProperty.call(deps || {}, s) ? deps[s] : {}; };
  const fn = new Function('require', 'module', 'exports', 'console', code);
  fn(req, mod, mod.exports, console);
  return { exports: mod.exports, calls };
}

/* ---------------------------------------------------------------- 1. 判定 */
section('hasEsm 判定 / CJS 原样');
ok('CJS 不判为 ESM', esm.hasEsm('const a=require("./x");module.exports=a;') === false);
ok('注释里 import 不命中', esm.hasEsm('// 不会 import app.js，无副作用') === false);
ok('字符串键 export 不命中', esm.hasEsm("var x={k:'export'};function exportFinance(){}") === false);
ok('obj.export() 不命中', esm.hasEsm('wx.createAnimation({}).step().export();') === false);
ok('import 命中', esm.hasEsm('import{__rest}from"tslib";') === true);
ok('export default 命中', esm.hasEsm('export default{};') === true);
ok('export*命中', esm.hasEsm('export*from"./x";') === true);
ok('CJS transpile 原样', esm.transpile('const a=require("./x");module.exports=a;') === 'const a=require("./x");module.exports=a;');
ok('.export() 代码原样', esm.transpile('wx.createAnimation({}).step().export();') === 'wx.createAnimation({}).step().export();');

const MP = rt.MP;
for (const f of ['app.js', 'pages/index/index.js', 'pages/finance/finance.js', 'pages/ops/ops.js']) {
  const p = path.join(MP, f);
  if (!fs.existsSync(p)) continue;
  const src = fs.readFileSync(p, 'utf8');
  ok('真实 CJS 文件原样: ' + f, esm.transpile(src) === src);
}

/* -------------------------------------------------------------- 2. import */
section('import 形态');
let out, m;
out = esm.transpile('import{__rest}from"tslib";export{__rest};');
m = run(out, { tslib: esm.tslibStub });
ok('具名导入 {__rest}', typeof m.exports.__rest === 'function' && m.calls[0] === 'tslib');

out = esm.transpile('import props from"./props";export{props};');
ok('默认导入取 .default', run(out, { './props': { default: { a: 1 } } }).exports.props.a === 1);
ok('默认导入取整份对象', run(out, { './props': { a: 2 } }).exports.props.a === 2);

out = esm.transpile('import X,{a,b as c}from"./m";export{X,a,c};');
m = run(out, { './m': { default: 10, a: 1, b: 2 } });
ok('默认+具名+as 别名', m.exports.X === 10 && m.exports.a === 1 && m.exports.c === 2);

out = esm.transpile('import * as ns from"./m";export{ns};');
ok('命名空间导入', run(out, { './m': { a: 1, b: 2 } }).exports.ns.a === 1);

out = esm.transpile('import"./poly";export default 1;');
m = run(out, { './poly': {} });
ok('副作用导入执行 require', m.calls.indexOf('./poly') >= 0 && m.exports.default === 1);

out = esm.transpile('import{a}from"./x";import{b}from"./y";export{a,b};');
m = run(out, { './x': { a: 3 }, './y': { b: 4 } });
ok('多条连续 import', m.exports.a === 3 && m.exports.b === 4 && m.calls.length === 2);

/* -------------------------------------------------------------- 3. export */
section('export 形态');
out = esm.transpile('export const a=1;export var b=2;export let c=3;');
m = run(out);
ok('export const/var/let', m.exports.a === 1 && m.exports.b === 2 && m.exports.c === 3);

out = esm.transpile('export function f(){return 7}export class K{constructor(){this.v=8}}');
m = run(out);
ok('export function/class', m.exports.f() === 7 && new m.exports.K().v === 8);

ok('export default object', run(esm.transpile('export default{a:1};')).exports.default.a === 1);
ok('export default ident', run(esm.transpile('const p={b:2};export default p;')).exports.default.b === 2);
ok('export default class', new (run(esm.transpile('export default class Q{constructor(){this.z=9}}')).exports.default)().z === 9);
ok('export default function', run(esm.transpile('export default function g(){return 5}')).exports.default() === 5);

out = esm.transpile('const a=1,b=2;export{a,b};');
ok('export {a,b}', run(out).exports.a === 1 && run(out).exports.b === 2);
ok('export {x as default}', run(esm.transpile('const t=3;export{t as default};')).exports.default === 3);

out = esm.transpile('export{default as Toast,show}from"./toast";');
m = run(out, { './toast': { default: 42, show: 43 } });
ok('re-export {default as X,...} from', m.exports.Toast === 42 && m.exports.show === 43);
ok('re-export {X as default} from', run(esm.transpile('export{D as default}from"./d";'), { './d': { D: 44 } }).exports.default === 44);

out = esm.transpile('export*from"./u";export*from"./v";');
m = run(out, { './u': { a: 1, b: 2 }, './v': { c: 3 } });
ok('export * from 复制具名导出', m.exports.a === 1 && m.exports.b === 2 && m.exports.c === 3);
ok('export * as ns from', run(esm.transpile('export * as ns from"./u";'), { './u': { a: 1 } }).exports.ns.a === 1);

out = esm.transpile('const x=1;export{};');
ok('export{} 空语句抹掉', !out.includes('export') && run(out).exports);

out = esm.transpile('const o={m(){return foo.step().export();}};export default o;');
ok('.export() 方法调用不被改写', out.includes('.export()') && out.includes('module.exports.default = o'));

/* ------------------------------------------- 4. 真实 TDesign 文件 + 真 loader */
section('真实文件 / runtime.js createLoader 集成');
const compBase = path.join(MP, 'miniprogram_npm/tdesign-miniprogram');
const ctx = rt.createRenderContext({
  apiBase: 'http://127.0.0.1:1', token: '', store: {},
  record: { mode: 'replay', fixtures: {}, state: '' }, events: [],
});
function loadFile(rel) { return ctx.loader(path.join(MP, rel)); }

let dialogMod = null, utilsMod = null, idxMod = null, loadErr = null;
try {
  dialogMod = loadFile('miniprogram_npm/tdesign-miniprogram/dialog/index.js');
  utilsMod = loadFile('miniprogram_npm/tdesign-miniprogram/common/utils.js');
  idxMod = loadFile('miniprogram_npm/tdesign-miniprogram/common/src/index.js');
} catch (e) { loadErr = e; }
ok('真实 ESM 文件加载无异常', !loadErr, loadErr && String(loadErr && loadErr.stack || loadErr).split('\n')[0]);
ok('dialog/index 默认导出 4 方法', !!dialogMod && dialogMod.default &&
  ['alert', 'confirm', 'close', 'action'].every((k) => typeof dialogMod.default[k] === 'function'));
ok('common/utils 具名导出', !!utilsMod && typeof utilsMod.classNames === 'function' && typeof utilsMod.getRect === 'function');
ok('common/src/index 经 export* 再导出', !!idxMod && typeof idxMod.SuperComponent === 'function' && typeof idxMod.wxComponent === 'function');
const esmSyntaxErr = (ctx.errors || []).filter((e) => /import|export|Unexpected token|SyntaxError/i.test(String(e.message)));
ok('ctx.errors 无 import/export 语法错', esmSyntaxErr.length === 0, JSON.stringify(esmSyntaxErr.slice(0, 3)));

/* 组件 def：新建 ctx，避免 loader 缓存导致 Component() 不再执行 */
function componentDef(rel) {
  const c = rt.createRenderContext({
    apiBase: 'http://127.0.0.1:1', token: '', store: {},
    record: { mode: 'replay', fixtures: {}, state: '' }, events: [],
  });
  return { def: rt.loadComponentDef(c, path.join(compBase, rel)), ctx: c };
}
for (const rel of ['notice-bar/notice-bar', 'button/button', 'chat-loading/chat-loading']) {
  const p = path.join(compBase, rel + '.js');
  if (!fs.existsSync(p)) continue;
  const r = componentDef(rel);
  const syntax = (r.ctx.errors || []).filter((e) => /import|export|SyntaxError/i.test(String(e.message)));
  ok('组件 def 非空且无语法错: ' + rel,
    !!r.def && !!r.def.properties && Object.keys(r.def.properties).length > 0 && syntax.length === 0,
    r.def ? '' : JSON.stringify((r.ctx.errors || []).slice(0, 2)));
}

console.log('\n==== 自检结果: pass=' + pass + ' fail=' + fail + ' ====');
process.exitCode = fail ? 1 : 0;
