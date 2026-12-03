/**
 * 页面渲染 CLI
 *   node build.js --record           # 连真实后端录制接口快照
 *   node build.js                    # 用快照离线渲染
 *   node build.js --only=pages/pos/pos
 *   node build.js --strict            # 组件样式缺失时退出码 1（默认只告警）
 * 产物：qa/workflow-20261108/render/<route>.html
 */
const fs = require('fs');
const path = require('path');
const rt = require('./runtime');
const wxml = require('./wxml');
const wxss = require('./wxss');

const ROOT = path.resolve(__dirname, '../../..');
const MP = rt.MP;
let OUT = path.join(ROOT, 'qa/workflow-20261108/render');
const FIXTURE_FILE = path.join(ROOT, 'qa/workflow-20261108/fixtures.json');
const API_BASE = process.env.QT_API_BASE || 'http://127.0.0.1:8011/api/v1';

process.on('unhandledRejection', () => {});
const args = process.argv.slice(2);
const RECORD = args.includes('--record');
const ONLY = (args.find((a) => a.startsWith('--only=')) || '').replace('--only=', '');
const THEME = (args.find((a) => a.startsWith('--theme=')) || '').replace('--theme=', '') || 'light';
const STATE = (args.find((a) => a.startsWith('--state=')) || '').replace('--state=', '') || '';
// --strict：组件样式缺失时以非零退出码阻塞（默认只打印，不阻塞）
const STRICT = args.includes('--strict');

function readJson(p, fallback) {
  try { return JSON.parse(fs.readFileSync(p, 'utf8')); } catch (e) { return fallback; }
}

function pageList() {
  const app = readJson(path.join(MP, 'app.json'), {});
  const pages = [...(app.pages || [])];
  for (const sp of app.subPackages || []) {
    for (const p of sp.pages) pages.push(sp.root + '/' + p);
  }
  return pages;
}

const wxssCache = new Map();
function compileWxss(file) {
  if (wxssCache.has(file)) return wxssCache.get(file);
  const css = wxss.compile(file);
  wxssCache.set(file, css);
  return css;
}

const wxmlCache = new Map();
function parseWxml(file) {
  if (wxmlCache.has(file)) return wxmlCache.get(file);
  const ast = wxml.parse(fs.readFileSync(file, 'utf8'));
  wxmlCache.set(file, ast);
  return ast;
}

/**
 * 组件路径解析。npm 组件（tdesign-miniprogram/xxx/xxx）在真机上由
 * 「构建 npm」产出的 miniprogram_npm 目录承载，不存在于页面目录下；
 * 旧逻辑只按页面目录拼接，导致 22 个 t-* 全局组件解析失败、整页渲染挂掉。
 */
function resolveFrom(baseDir, p) {
  const norm = String(p).replace(/\\/g, '/');
  if (norm.startsWith('/')) {
    const abs = norm.replace(/^\/+/, '');
    return abs;
  }
  const candidates = [
    path.posix.normalize(baseDir + '/' + norm),
    norm,
    'miniprogram_npm/' + norm,
  ];
  for (const c of candidates) {
    if (fs.existsSync(path.join(MP, c + '.wxml'))) return c;
  }
  return candidates[0];
}

function resolveComp(p, route) {
  return resolveFrom(path.posix.dirname(route), p);
}

/** 收集 WXML AST 里出现过的全部标签名（含 block/wxs 等内置标签，后续与组件表求交即可）。 */
function collectTags(node, out = new Set()) {
  for (const ch of (node.children || [])) {
    if (ch.type !== 'element') continue;
    out.add(ch.tag);
    collectTags(ch, out);
  }
  return out;
}

const compJsonCache = new Map();
function componentJson(compPath) {
  if (compJsonCache.has(compPath)) return compJsonCache.get(compPath);
  const json = readJson(path.join(MP, compPath + '.json'), {});
  compJsonCache.set(compPath, json);
  return json;
}

const compCssCache = new Map();
function componentCss(file, tag) {
  const key = file + '|' + tag;
  if (compCssCache.has(key)) return compCssCache.get(key);
  const css = wxss.compile(file, { hostTag: tag });
  compCssCache.set(key, css);
  return css;
}

/**
 * 组件样式按需注入：只有页面 WXML 里真正出现过的组件才注入 WXSS。
 * app.json 全局注册了 54 个组件，全量注入会让每个产物凭空多出几百 KB。
 * 组件内部再引用组件时补一层（最深两层），足够覆盖 TDesign 的套娃结构。
 */
function componentStyleBlocks(ast, ctx) {
  const using = ctx.usingComponents || {};
  const blocks = [];
  const seen = new Set();
  const queue = [];
  for (const tag of collectTags(ast)) {
    if (using[tag]) queue.push({ tag, compPath: using[tag], depth: 1 });
  }
  while (queue.length) {
    const { tag, compPath, depth } = queue.shift();
    const key = tag + '|' + compPath;
    if (seen.has(key)) continue;
    seen.add(key);
    const f = path.join(MP, compPath + '.wxss');
    if (fs.existsSync(f)) blocks.push('/* ' + tag + ' */\n' + componentCss(f, tag));
    if (depth >= 2) continue;
    const innerWxml = path.join(MP, compPath + '.wxml');
    if (!fs.existsSync(innerWxml)) continue;
    let innerAst;
    try { innerAst = parseWxml(innerWxml); } catch (e) { continue; }
    const innerJson = componentJson(compPath);
    const innerUsing = innerJson.usingComponents || {};
    const base = path.posix.dirname(compPath);
    for (const t2 of collectTags(innerAst)) {
      const spec = innerUsing[t2] || using[t2];
      if (!spec) continue;
      queue.push({ tag: t2, compPath: resolveFrom(base, spec), depth: depth + 1 });
    }
  }
  return blocks;
}

/** 产物 CSS 里是否有该标签的样式规则（宽松：`.t-tag` 缺失时再试去掉 `t-` 前缀）。
 * 边界字符集含 BEM 的 `_` 与修饰符 `-`；另试复数别名（TDesign 自己就有
 * t-step-item → .t-steps-item 的命名怪癖）（2026-11-16）。 */
function hasTagStyle(css, tag) {
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const cands = [tag, tag.replace(/^t-/, ''), tag.replace(/-item$/, 's-item')];
  return cands.some((c) => new RegExp('\\.' + esc(c) + '[\\s{,:_-]').test(css));
}

function buildHtml(route, data, ctx) {
  const wxmlPath = path.join(MP, route + '.wxml');
  const ast = parseWxml(wxmlPath);
  const scope = Object.create(null);
  Object.assign(scope, data);
  for (const mod of wxml.wxsModules(ast, ctx)) {
    if (!mod.attrs.module) continue;
    if (mod.attrs.src) scope[mod.attrs.module] = wxml.loadWxs(mod.attrs.src, ctx);
    else scope[mod.attrs.module] = wxml.evalInlineWxs(wxml.wxsText(mod));
  }
  const body = wxml.renderNodes(ast.children, scope, ctx);

  const appCss = compileWxss(path.join(MP, 'app.wxss'));
  const pageCss = compileWxss(path.join(MP, route + '.wxss'));
  // 组件样式：只注入本页 WXML 实际用到的组件（+ 一层嵌套引用）
  const compCss = componentStyleBlocks(ast, ctx).join('\n');
  const allCss = [wxss.BASE_CSS, appCss, pageCss, compCss].join('\n');

  const html = `<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=375, initial-scale=1">
<title>${route}</title>
<style>${wxss.BASE_CSS}</style>
<style>${appCss}</style>
<style>${pageCss}</style>
<style>${compCss}</style>
</head><body>${body}</body></html>`;
  return { html, css: allCss, tags: collectTags(ast) };
}

async function main() {
  let folder = 'render';
  if (STATE) folder += '-' + STATE;
  if (THEME === 'dark') folder += '-dark';
  OUT = path.join(ROOT, 'qa/workflow-20261108', folder);
  fs.mkdirSync(OUT, { recursive: true });
  const fixtures = RECORD ? { fixtures: {}, mode: 'record', state: STATE } : { fixtures: readJson(FIXTURE_FILE, {}), mode: 'replay', state: STATE };
  const token = (() => {
    try { return fs.readFileSync(path.join(ROOT, 'qa/workflow-20261108/token.txt'), 'utf8').trim(); } catch (e) { return ''; }
  })();
  const login = readJson(path.join(ROOT, 'qa/workflow-20261108/merchant.json'), {});

  const store = {
    accessToken: token,
    merchantId: login.merchant_id || '',
    merchantName: login.merchant_name || '',
    skinManual: '',
    apiBase: API_BASE,
    theme: THEME,
  };
  const events = [];
  const ctx = rt.createRenderContext({ apiBase: API_BASE, token, store, record: fixtures, events });
  ctx.parseWxml = parseWxml;
  ctx.loadComponentDef = (abs) => rt.loadComponentDef(ctx, abs);

  const appJson = readJson(path.join(MP, 'app.json'), {});
  const globalComps = appJson.usingComponents || {};

  const routes = pageList().filter((r) => !ONLY || r.includes(ONLY));
  const report = [];
  const componentStyleMissing = [];

  for (const route of routes) {
    const pageJsonPath = path.join(MP, route + '.json');
    const pageJson = readJson(pageJsonPath, {});
    ctx.usingComponents = Object.assign({}, globalComps, pageJson.usingComponents || {});
    // 组件搜索路径：绝对路径 → 页面目录 → 小程序根 → npm 构建产物（miniprogram_npm）
    const resolved = {};
    for (const [tag, p] of Object.entries(ctx.usingComponents)) {
      resolved[tag] = resolveComp(p, route);
    }
    ctx.usingComponents = resolved;
    ctx.baseDir = path.dirname(path.join(MP, route));
    events.length = 0;
    const page = await rt.runPage(ctx, route, {});
    if (!page) { report.push({ route, ok: false, reason: 'instantiate failed' }); continue; }
    let html = '';
    let built = null;
    try {
      built = buildHtml(route, page.data, ctx);
      html = built.html;
    } catch (e) {
      report.push({ route, ok: false, reason: 'render failed: ' + (e && e.message) });
      continue;
    }
    // P0-4 产物断言：页面用到的 t-* 组件必须在产物 CSS 里有对应类规则
    for (const tag of built.tags) {
      if (!tag.startsWith('t-') || !ctx.usingComponents[tag]) continue;
      if (!hasTagStyle(built.css, tag)) componentStyleMissing.push({ route, tag });
    }
    const outFile = path.join(OUT, route.replace(/\//g, '__') + '.html');
    fs.writeFileSync(outFile, html, 'utf8');
    report.push({
      route,
      ok: true,
      bytes: Buffer.byteLength(html),
      setDataCount: page.__setDataCount,
      setDataBytes: page.__setDataBytes,
      emptyNodes: (html.match(/class="[^"]*empty/g) || []).length,
      toast: events.filter((e) => e.type === 'toast').map((e) => e.title),
      errors: events.filter((e) => e.type === 'request-error' || e.type === 'fixture-miss').slice(0, 5),
    });
  }

  if (RECORD) fs.writeFileSync(FIXTURE_FILE, JSON.stringify(fixtures.fixtures, null, 1), 'utf8');

  const summary = {
    mode: RECORD ? 'record' : 'replay',
    pages: report.length,
    ok: report.filter((r) => r.ok).length,
    runtimeErrors: ctx.errors,
    fixtures: Object.keys(fixtures.fixtures).length,
    componentStyleMissing,
    report,
  };
  fs.writeFileSync(path.join(ROOT, 'qa/workflow-20261108/render-report.json'), JSON.stringify(summary, null, 2), 'utf8');
  console.log(`[render] mode=${summary.mode} ok=${summary.ok}/${summary.pages} fixtures=${summary.fixtures}`);
  console.log(`component style missing: ${componentStyleMissing.length}`);
  for (const m of componentStyleMissing.slice(0, 20)) console.log('  style missing:', m.route, m.tag);
  if (STRICT && componentStyleMissing.length) process.exitCode = 1;
  for (const e of ctx.errors.slice(0, 12)) console.log('  runtime error:', e.scope, '-', String(e.message).split('\n')[0]);
  for (const r of report.filter((x) => !x.ok)) console.log('  page fail:', r.route, r.reason);
  const errs = report.filter((r) => r.errors && r.errors.length);
  for (const r of errs.slice(0, 10)) console.log('  api warn:', r.route, JSON.stringify(r.errors).slice(0, 200));
  process.exit(STRICT && componentStyleMissing.length ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(1); });
