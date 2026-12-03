/**
 * 轻量 ESM → CommonJS 转译器（零依赖，服务离线渲染运行时）
 *
 * 背景：TDesign 组件 JS 是压缩过的 ESM（import/export），而 runtime.js 的
 * createLoader() 用 `new Function` 按 CommonJS 执行，遇到 import/export 会直接
 * 抛 `SyntaxError: Cannot use import statement outside a module`。这里做一层
 * 极薄的静态转译，把 ESM 语句改写成等价的 require / module.exports 形式。
 *
 * 覆盖的语法形态（均为本项目 miniprogram_npm/tdesign-miniprogram 实际出现过的子集）：
 *   import{__rest}from"tslib"          具名导入
 *   import props from"./props"         默认导入
 *   import X,{a,b}from"..."            默认 + 具名
 *   import{a,b as c}from"..."          具名 + as 别名
 *   import * as ns from"..."           命名空间
 *   import"...";                       仅副作用导入
 *   export default {...} / props / class / function    默认导出
 *   export const/var/let x=...         变量导出
 *   export function/class x            函数/类导出
 *   export {a,b} / {x as y}            具名导出（含 as default）
 *   export {a,b} from"..."             具名再导出（含 default as / as default）
 *   export * from"..."                 星号再导出（复制到 module.exports）
 *   export * as ns from"..."           命名空间再导出
 *
 * 设计要点：
 *   - 只在 hasEsm() 命中真正 ESM 语句时才转译，CommonJS 文件原样返回。
 *   - 关键字匹配用「负向后顾 + 前顾」锚定到语句边界，跳过 `obj.export()`、
 *     `important`、`exports`、字符串/注释里的 import/export 等误匹配。
 *   - 默认导入用 interop：模块带 .default 取之，否则取整份 module.exports，
 *     兼容「直接 module.exports 对象」与「带 .default」两种下游。
 *   - 所有导出都挂到 module.exports.<name>（不整体重赋值），与 createLoader
 *     的 `mod = {exports:{}}` 模型一致。
 */

'use strict';

/* -------------------------------------------------------------- tslib stub */
// TDesign 压缩产物只用到 __rest / __decorate / __awaiter；按任务要求再补齐
// __assign / __spreadArray。createLoader 的 req('tslib') 会直接返回这个对象，
// 避免 require 一个未安装的裸模块而抛错。
function __rest(s, e) {
  var t = {}, p;
  for (p in s) if (Object.prototype.hasOwnProperty.call(s, p) && e.indexOf(p) < 0) t[p] = s[p];
  if (s != null && typeof Object.getOwnPropertySymbols === 'function') {
    var syms = Object.getOwnPropertySymbols(s);
    for (var i = 0; i < syms.length; i++) {
      if (e.indexOf(syms[i]) < 0 && Object.prototype.propertyIsEnumerable.call(s, syms[i])) t[syms[i]] = s[syms[i]];
    }
  }
  return t;
}
function __assign() {
  var args = arguments, t = args[0], i, p, s, syms, j;
  for (i = 1; i < args.length; i++) {
    s = args[i];
    if (s == null) continue;
    for (p in s) if (Object.prototype.hasOwnProperty.call(s, p)) t[p] = s[p];
    if (typeof Object.getOwnPropertySymbols === 'function') {
      syms = Object.getOwnPropertySymbols(s);
      for (j = 0; j < syms.length; j++) t[syms[j]] = s[syms[j]];
    }
  }
  return t;
}
function __spreadArray(to, from, pack) {
  var ar, i, l;
  if (pack || arguments.length === 2) {
    for (i = 0, l = from.length; i < l; i++) {
      if (ar || !(i in from)) {
        if (!ar) ar = Array.prototype.slice.call(from, 0, i);
        ar[i] = from[i];
      }
    }
  }
  return to.concat(ar || from);
}
// __decorate 必须是「真」实现：TDesign 的 `X=__decorate([wxComponent()],X)` 靠它
// 触发 wxComponent 装饰器里的 Component(def) 注册，空壳化就是因为这一步没跑。
function __decorate(decorators, target, key, desc) {
  var c = arguments.length,
      r = c < 3 ? target : desc === null ? (desc = Object.getOwnPropertyDescriptor(target, key)) : desc,
      d, i;
  if (typeof Reflect === 'object' && typeof Reflect.decorate === 'function') {
    r = Reflect.decorate(decorators, target, key, desc);
  } else {
    for (i = decorators.length - 1; i >= 0; i--) {
      if (d = decorators[i]) r = (c < 3 ? d(r) : c > 3 ? d(target, key, r) : d(target, key)) || r;
    }
  }
  return c > 3 && r && Object.defineProperty(target, key, r), r;
}
function __awaiter(thisArg, _arguments, P, generator) {
  function adopt(value) { return value instanceof P ? value : new P(function (resolve) { resolve(value); }); }
  return new (P || (P = Promise))(function (resolve, reject) {
    function fulfilled(value) { try { step(generator.next(value)); } catch (e) { reject(e); } }
    function rejected(value) { try { step(generator['throw'](value)); } catch (e) { reject(e); } }
    function step(result) { result.done ? resolve(result.value) : adopt(result.value).then(fulfilled, rejected); }
    step((generator = generator.apply(thisArg, _arguments || [])).next());
  });
}

const tslibStub = { __rest, __assign, __spreadArray, __decorate, __awaiter };

/* ------------------------------------------------------------- 正则与工具 */
// 语句边界：前面不能是标识符字符 / $ / . / 引号 / 反引号（跳过 .export()、
// important、字符串里的关键字）。正则字面量里的 ` 只是普通字符，无需转义。
const IMPORT_RE = /(?<![$\w.'"`])import(?=[\s{*'"])\s*(?:([^;]*?)\s*from\s*)?("|')([^"']+)\2\s*;/g;
// group1 = 绑定子句；group3 = 模块说明符

const EXPORT_STAR_RE = /(?<![$\w.'"`])export\s*\*\s*(?:as\s+([\w$]+)\s+)?from\s*("|')([^"']+)\2\s*;/g;
// group1 = 可选 `as ns`；group3 = 模块说明符

const EXPORT_NAMED_FROM_RE = /(?<![$\w.'"`])export\s*\{([^}]*)\}\s*from\s*("|')([^"']+)\2\s*;/g;
// group1 = 名字列表；group3 = 模块说明符

const EXPORT_LIST_RE = /(?<![$\w.'"`])export\s*\{([^}]*)\}\s*;/g;
const EXPORT_DEFAULT_RE = /(?<![$\w.'"`])export\s+default\b/g;
const EXPORT_DECL_RE = /(?<![$\w.'"`])export\s+(const|let|var|function\*?|class)\s+([A-Za-z_$][\w$]*)/g;

const ALL_RE = [IMPORT_RE, EXPORT_STAR_RE, EXPORT_NAMED_FROM_RE, EXPORT_LIST_RE, EXPORT_DEFAULT_RE, EXPORT_DECL_RE];

/** 是否含真正的 ESM 语句（用同一批正则做存在性判定，避免把 CJS 里的
 *  `export` 字符串键 / `import` 注释误判为需要转译）。 */
function hasEsm(code) {
  for (const re of ALL_RE) {
    re.lastIndex = 0;
    const hit = re.test(code);
    re.lastIndex = 0;
    if (hit) return true;
  }
  return false;
}

/** 解析 import 绑定子句：{ defaultName, namespace, named:[[imported, local]] } */
function parseClause(clause) {
  const r = { defaultName: null, namespace: null, named: [] };
  if (!clause) return r;
  let s = clause.trim();
  const brace = s.match(/\{([\s\S]*?)\}/);
  if (brace) {
    for (const part of brace[1].split(',')) {
      const p = part.trim();
      if (!p) continue;
      const m = p.match(/^([\w$]+)(?:\s+as\s+([\w$]+))?$/);
      if (m) r.named.push([m[1], m[2] || m[1]]);
    }
    s = s.replace(/\{[\s\S]*?\}/, '').replace(/^\s*,|,\s*$/g, '').trim();
  }
  if (!s) return r;
  const ns = s.match(/\*\s+as\s+([\w$]+)/);
  if (ns) r.namespace = ns[1];
  const def = s.match(/^([A-Za-z_$][\w$]*)/);
  if (def && def[1] !== 'as') r.defaultName = def[1];
  return r;
}

/** 生成一条 import 对应的 require + 变量声明 */
function genImport(clause, spec, uid) {
  const m = uid();
  // 默认导入 interop：带 .default 优先，否则取整份 module.exports
  let s = 'const ' + m + '=require(' + JSON.stringify(spec) + ');';
  const c = parseClause(clause);
  if (c.namespace) s += 'const ' + c.namespace + '=' + m + ';';
  if (c.defaultName) {
    s += 'const ' + c.defaultName + '=((x)=>x&&typeof x==="object"&&"default" in x?x.default:x)(' + m + ');';
  }
  for (const [imported, local] of c.named) {
    s += 'const ' + local + '=' + m + '[' + JSON.stringify(imported) + '];';
  }
  return s;
}

/** 解析 export 名字列表，生成 module.exports 赋值；fromMod 非空表示再导出 */
function genExportList(names, fromMod) {
  let s = '';
  for (const part of String(names).split(',')) {
    const p = part.trim();
    if (!p) continue;
    const m = p.match(/^([\w$]+)(?:\s+as\s+([\w$]+))?$/);
    if (!m) continue;
    const src = m[1], dst = m[2] || m[1];
    const val = fromMod ? fromMod + '[' + JSON.stringify(src) + ']' : src;
    s += 'module.exports[' + JSON.stringify(dst) + ']=' + val + ';';
  }
  return s;
}

/**
 * 把 ESM 源码转成 CommonJS；非 ESM 原样返回。
 * @param {string} code 源文件内容
 * @returns {string} 转译后代码
 */
function transpile(code) {
  if (!hasEsm(code)) return code;
  let counter = 0;
  const uid = () => '__esm_' + (counter++);
  const trailing = [];
  let out = code;

  // 1) export * [as ns] from "..."
  out = out.replace(EXPORT_STAR_RE, (_, asName, _q, spec) => {
    const m = uid();
    const req = 'var ' + m + '=require(' + JSON.stringify(spec) + ');';
    if (asName) return req + 'module.exports[' + JSON.stringify(asName) + ']=' + m + ';';
    return req + '(function(s,t){Object.keys(s).forEach(function(k){'
      + 'if(k!=="default"&&k!=="__esModule"&&!(k in t))t[k]=s[k];});})(' + m + ',module.exports);';
  });

  // 2) export {..} from "..."
  out = out.replace(EXPORT_NAMED_FROM_RE, (_, names, _q, spec) => {
    const m = uid();
    return 'var ' + m + '=require(' + JSON.stringify(spec) + ');' + genExportList(names, m);
  });

  // 3) export {..};  （本地具名导出 / export{}; 空语句直接抹掉）
  out = out.replace(EXPORT_LIST_RE, (_, names) => genExportList(names, null));

  // 4) export default <expr>  →  module.exports.default = <expr>
  out = out.replace(EXPORT_DEFAULT_RE, 'module.exports.default =');

  // 5) export const/let/var/function/class NAME → 去掉 export，保留声明，
  //    导出赋值统一追加到文件末尾（避免函数体/对象里的分号干扰切句）。
  out = out.replace(EXPORT_DECL_RE, (_, kw, name) => {
    trailing.push('module.exports[' + JSON.stringify(name) + ']=' + name + ';');
    return kw + ' ' + name;
  });

  // 6) import → require + 变量声明
  out = out.replace(IMPORT_RE, (_, clause, _q, spec) => genImport(clause, spec, uid));

  if (trailing.length) out += '\n' + trailing.join('');
  return out;
}

module.exports = { transpile, hasEsm, tslibStub, parseClause };
