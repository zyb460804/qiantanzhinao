/**
 * WXML 解析 + 渲染（子集实现，覆盖本项目实际用法）
 *
 * 支持：wx:if / wx:elif / wx:else、wx:for（含 wx:for-item / wx:for-index / wx:key）、
 *      block、自定义组件（properties 默认值 + 属性覆盖）、<wxs src module>、
 *      {{ }} 表达式（用 with(scope) 求值，语义与 WXML 一致）。
 * 不支持（本项目未使用）：template / import / include / slot 复杂用法。
 */
const fs = require('fs');
const path = require('path');

/** 找下一个真正的标签起始 '<'：跳过 {{ }} 插值内部的比较符（如 {{index + 1 < 10 ? ...}}）。 */
function nextTagStart(src, from) {
  let i = from;
  while (i < src.length) {
    const lt = src.indexOf('<', i);
    if (lt < 0) return -1;
    const open = src.lastIndexOf('{{', lt);
    const close = src.lastIndexOf('}}', lt);
    if (open > close) {
      // 落在插值内部，跳到插值结束之后继续找
      const end = src.indexOf('}}', lt);
      if (end < 0) return -1;
      i = end + 2;
      continue;
    }
    return lt;
  }
  return -1;
}

function parse(source) {
  const root = { type: 'root', children: [] };
  const stack = [root];
  let i = 0;
  const n = source.length;

  const pushText = (text) => {
    if (!text) return;
    stack[stack.length - 1].children.push({ type: 'text', text });
  };

  while (i < n) {
    const lt = nextTagStart(source, i);
    if (lt < 0) { pushText(source.slice(i)); break; }
    if (lt > i) pushText(source.slice(i, lt));
    if (source.startsWith('<!--', lt)) {
      const end = source.indexOf('-->', lt);
      i = end < 0 ? n : end + 3;
      continue;
    }
    const gt = findTagEnd(source, lt);
    if (gt < 0) { pushText(source.slice(lt)); break; }
    const raw = source.slice(lt + 1, gt);
    i = gt + 1;
    if (raw.startsWith('/')) {
      const name = raw.slice(1).trim();
      // 容错：找到最近的同名节点关闭
      for (let k = stack.length - 1; k > 0; k -= 1) {
        if (stack[k].tag === name) { stack.length = k; break; }
      }
      continue;
    }
    const selfClose = raw.endsWith('/');
    const body = selfClose ? raw.slice(0, -1) : raw;
    const m = body.match(/^([a-zA-Z][\w-]*)([\s\S]*)$/);
    if (!m) continue;
    const tag = m[1];
    const node = { type: 'element', tag, attrs: parseAttrs(m[2]), children: [] };
    stack[stack.length - 1].children.push(node);
    if (!selfClose && !['image', 'input', 'icon', 'progress', 'br', 'slot'].includes(tag)) {
      stack.push(node);
    }
  }
  return root;
}

function findTagEnd(src, start) {
  let quote = null;
  for (let i = start + 1; i < src.length; i += 1) {
    const c = src[i];
    if (quote) {
      if (c === quote) quote = null;
    } else if (c === '"' || c === "'") {
      quote = c;
    } else if (c === '>') {
      return i;
    }
  }
  return -1;
}

function parseAttrs(str) {
  const attrs = {};
  const re = /([^\s=]+)(?:\s*=\s*("([^"]*)"|'([^']*)'))?/g;
  let m;
  while ((m = re.exec(str))) {
    if (!m[1]) continue;
    attrs[m[1]] = m[3] !== undefined ? m[3] : (m[4] !== undefined ? m[4] : '');
  }
  return attrs;
}

/* --------------------------------------------------------------- 表达式 */

const exprCache = new Map();
function evalExpr(expr, scope) {
  let fn = exprCache.get(expr);
  if (!fn) {
    try {
      fn = new Function('__s', 'with(__s){ return (' + expr + '); }');
    } catch (e) {
      fn = () => undefined;
    }
    exprCache.set(expr, fn);
  }
  try {
    return fn(scope);
  } catch (e) {
    return undefined;
  }
}

const INTERP = /\{\{([\s\S]*?)\}\}/g;

function interpolate(str, scope) {
  if (typeof str !== 'string' || str.indexOf('{{') < 0) return str;
  const single = str.match(/^\{\{([\s\S]*)\}\}$/);
  if (single && str.indexOf('{{', 2) < 0) {
    const v = evalExpr(single[1], scope);
    return v === undefined || v === null ? '' : v;
  }
  return str.replace(INTERP, (_, e) => {
    const v = evalExpr(e, scope);
    return v === undefined || v === null ? '' : String(v);
  });
}

/* ----------------------------------------------------------------- 渲染 */

const VOID_TAGS = new Set(['image', 'input', 'icon', 'br', 'progress', 'wxs']);
const PASSTHROUGH_CLASS = true;

function escapeAttr(s) {
  return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
}
function escapeText(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function wxsText(node) {
  return (node.children || []).map((c) => (c.type === 'text' ? c.text : '')).join('');
}

function wxsModules(node, ctx) {
  // 收集 <wxs src="..." module="x">
  const list = [];
  const walk = (nodes) => {
    for (const ch of nodes) {
      if (ch.type !== 'element') continue;
      if (ch.tag === 'wxs') list.push(ch);
      else if (ch.children) walk(ch.children);
    }
  };
  walk(node.children || []);
  return list;
}

function evalInlineWxs(code) {
  const mod = { exports: {} };
  try {
    // eslint-disable-next-line no-new-func
    const fn = new Function('module', 'exports', 'require', code);
    fn(mod, mod.exports, () => ({}));
  } catch (e) {
    return {};
  }
  return mod.exports;
}

function loadWxs(src, ctx) {
  const abs = src.startsWith('/') ? path.join(ctx.MP, src) : path.resolve(ctx.baseDir || ctx.MP, src);
  if (!fs.existsSync(abs)) return {};
  const code = fs.readFileSync(abs, 'utf8');
  const mod = { exports: {} };
  try {
    const fn = new Function('module', 'exports', 'require', code);
    fn(mod, mod.exports, () => ({}));
  } catch (e) {
    return {};
  }
  return mod.exports;
}

function renderNodes(nodes, scope, ctx) {
  let out = '';
  let ifChainMatched = null; // null = 未进入条件链
  for (const node of nodes) {
    if (node.type === 'text') {
      const v = interpolate(node.text, scope);
      if (v !== '') out += escapeText(v);
      continue;
    }
    if (node.tag === 'wxs' || node.tag === 'import' || node.tag === 'include') continue;
    if (node.tag === 'template' && node.attrs.name) continue;

    const a = node.attrs || {};
    if (Object.prototype.hasOwnProperty.call(a, 'wx:if')) {
      const cond = !!interpolate(a['wx:if'], scope);
      ifChainMatched = cond;
      if (!cond) continue;
    } else if (Object.prototype.hasOwnProperty.call(a, 'wx:elif')) {
      if (ifChainMatched) continue;
      const cond = !!interpolate(a['wx:elif'], scope);
      ifChainMatched = ifChainMatched || cond;
      if (!cond) continue;
    } else if (Object.prototype.hasOwnProperty.call(a, 'wx:else')) {
      if (ifChainMatched) { ifChainMatched = null; continue; }
      ifChainMatched = null;
    } else {
      ifChainMatched = null;
    }

    if (Object.prototype.hasOwnProperty.call(a, 'wx:for')) {
      const list = interpolate(a['wx:for'], scope);
      const itemName = a['wx:for-item'] || 'item';
      const indexName = a['wx:for-index'] || 'index';
      const arr = Array.isArray(list) ? list : (typeof list === 'number' ? Array.from({ length: list }, (_, i) => i) : []);
      arr.forEach((item, idx) => {
        const inner = Object.create(scope);
        inner[itemName] = item;
        inner[indexName] = idx;
        out += renderElement(node, inner, ctx, { skipLoops: true });
      });
      continue;
    }
    out += renderElement(node, scope, ctx, {});
  }
  return out;
}

function classAttr(attrs, scope) {
  // 静态快照不渲染 hover-class：hover 是触控瞬态（wx button/view 触摸期才挂类），
  // 静态烘焙会让 TDesign 按钮恒呈按压色（如 outline 钮字色落到 --td-brand-color-active），
  // 造成 a11y 对比度误报（2026-11-16 v6 改版排查）。
  const cls = attrs.class || '';
  const v = interpolate(cls, scope);
  return v ? String(v) : '';
}

function renderElement(node, scope, ctx, flags) {
  const a = node.attrs || {};
  if (node.tag === 'block') return renderNodes(node.children || [], scope, ctx);

  // 插槽透传：自定义组件的默认 slot 与具名 slot 必须保留调用方内容，
  // 否则 t-swipe-cell / t-chat-list 这类「纯容器型」组件会把整块页面 DOM 吞掉。
  if (node.tag === 'slot') {
    const slotName = a.name ? String(interpolate(a.name, scope)) : '';
    const slots = ctx.__slots;
    if (slots) {
      const html = slotName ? slots.named[slotName] : slots.default;
      if (html) return html;
    }
    return renderNodes(node.children || [], scope, ctx);
  }

  // 自定义组件
  const compPath = ctx.usingComponents && ctx.usingComponents[node.tag];
  if (compPath) return renderComponent(node, scope, ctx, compPath);

  let inner = flags.skipLoops ? renderChildrenNoLoop(node, scope, ctx) : renderNodes(node.children || [], scope, ctx);

  // 样式与属性
  const styleParts = [];
  if (a.style) styleParts.push(interpolate(a.style, scope));
  const cls = classAttr(a, scope);

  // image：用背景图近似（本地/远程资源可用时可直接显示）
  if (node.tag === 'image') {
    const src = interpolate(a.src || '', scope);
    const mode = interpolate(a.mode || '', scope);
    const size = mode === 'aspectFill' || mode === 'aspectFit' ? 'cover' : '100% 100%';
    if (src) styleParts.push('background-image:url("' + src + '")', 'background-size:' + (mode === 'aspectFit' ? 'contain' : size), 'background-position:center', 'background-repeat:no-repeat');
    return '<image class="' + escapeAttr(cls) + '" style="' + escapeAttr(styleParts.join(';')) + '">' + '</image>';
  }

  let attrs = '';
  if (cls) attrs += ' class="' + escapeAttr(cls) + '"';
  if (styleParts.length) attrs += ' style="' + escapeAttr(styleParts.join(';')) + '"';
  // data-* 透出，便于截图后定位元素
  for (const k of Object.keys(a)) {
    if (k.startsWith('data-')) {
      attrs += ' ' + k + '="' + escapeAttr(interpolate(a[k], scope)) + '"';
    }
  }
  if (a.id) attrs += ' id="' + escapeAttr(interpolate(a.id, scope)) + '"';
  // 真实可点击标记：只有 bindtap / catchtap / <button> 才算热区。
  // 走查脚本据此测量命中面积，避免把 t-tag / meta-pill 这类静态标签误判成小热区。
  const tappable = node.tag === 'button' || Object.keys(a).some((k) => /^(bind|catch|mut-bind):?tap$/.test(k));
  if (tappable) attrs += ' data-tap="1"';
  if (Object.prototype.hasOwnProperty.call(a, 'scroll-x')) attrs += ' scroll-x';
  if (Object.prototype.hasOwnProperty.call(a, 'scroll-y')) attrs += ' scroll-y';
  if (node.tag === 'input' || node.tag === 'textarea') {
    const val = interpolate(a.value || '', scope);
    const ph = interpolate(a.placeholder || '', scope);
    const valAttr = String(val) === '' ? '' : ' value="' + escapeAttr(String(val)) + '"';
    // HTML 的 <input> 是 void 元素：placeholder 必须走原生属性。
    // 旧实现塞了 <span class="__ph">，浏览器会把 span 提成同级 flex item，
    // 把输入框挤到几十像素、占位文字竖排（catalog 搜索框就是这么坏掉的）。
    if (node.tag === 'input') {
      const phAttr = ph ? ' placeholder="' + escapeAttr(ph) + '"' : '';
      return '<input' + attrs + valAttr + phAttr + '>';
    }
    const inner = String(val) === '' && ph ? '<span class="__ph">' + escapeText(ph) + '</span>' : escapeText(val);
    return '<textarea' + attrs + valAttr + '>' + inner + '</textarea>';
  }
  if (VOID_TAGS.has(node.tag)) return '<' + node.tag + attrs + '></' + node.tag + '>';
  return '<' + node.tag + attrs + '>' + inner + '</' + node.tag + '>';
}

function renderChildrenNoLoop(node, scope, ctx) {
  const a = node.attrs || {};
  // 单次渲染时也应让 wx:for 失效吗？—— 调用方已在循环里逐项展开，这里只渲染子节点
  return renderNodes(node.children || [], scope, ctx);
}

/* ------------------------------------------------------------- 自定义组件 */

/**
 * TDesign 组件的根类名有一部分由 JS observers 计算（模板里是
 * `class="class {{className}}"` 或 `class="class t-class t-tag"`）。
 * 离线渲染器不执行 observers，theme / variant / size 这些修饰符全部丢失，
 * 于是组件 WXSS 里 `.t-tag--primary{...}` 之类的规则一条都不生效 ——
 * 截图里标签没有颜色、按钮没有底色，但 `componentStyleMissing` 依然是 0。
 *
 * 这里不硬编码组件清单：直接读组件自己的 WXSS，抽出所有 `.t-xxx--yyy` 修饰符，
 * 再按调用方传进来的 props 反推一份等价 className。新增组件自动生效。
 */
const TD_MOD_CACHE = new Map();
function tdClassName(tag, abs, props) {
  if (!tag || !tag.startsWith('t-')) return '';
  const wxss = abs + '.wxss';
  let mods = TD_MOD_CACHE.get(wxss);
  if (!mods) {
    mods = new Set();
    if (fs.existsSync(wxss)) {
      const css = fs.readFileSync(wxss, 'utf8');
      const re = new RegExp('\\.' + tag + '--([a-z0-9-]+)', 'g');
      let m;
      while ((m = re.exec(css))) mods.add(m[1]);
    }
    TD_MOD_CACHE.set(wxss, mods);
  }
  const out = [tag];
  const add = (v) => {
    if (!v || typeof v !== 'string' || !/^[a-z0-9-]+$/.test(v)) return;
    if (mods.has(v)) out.push(tag + '--' + v);
    if (mods.has('size-' + v)) out.push(tag + '--size-' + v);
  };
  for (const k of ['theme', 'variant', 'size', 'shape', 'status', 'state', 'mode', 'align', 'placement']) add(props[k]);
  for (const k of ['block', 'disabled', 'loading', 'closable', 'round', 'square', 'circle', 'text', 'ghost', 'light', 'outline', 'danger']) {
    if (props[k] === true && mods.has(k)) out.push(tag + '--' + k);
  }
  return Array.from(new Set(out)).join(' ');
}

function renderComponent(node, scope, ctx, compPath) {
  const abs = compPath.startsWith('/') ? path.join(ctx.MP, compPath) : path.resolve(ctx.MP, compPath);
  const def = ctx.loadComponentDef ? ctx.loadComponentDef(abs) : null;
  const props = {};
  if (def && def.properties) {
    for (const [k, v] of Object.entries(def.properties)) {
      props[k] = v && typeof v === 'object' && 'value' in v ? v.value : undefined;
    }
  }
  const a = node.attrs || {};
  for (const k of Object.keys(a)) {
    if (k.startsWith('wx:') || k === 'class' || k === 'style' || k === 'id' || k.startsWith('data-') || k.startsWith('bind') || k.startsWith('catch')) continue;
    props[k] = interpolate(a[k], scope);
  }
  // 组件默认值做类型归一（字符串数字等保持原样即可）
  const compScope = Object.assign(Object.create(null), props);
  if (def && def.data) Object.assign(compScope, def.data);
  Object.assign(compScope, props);

  // 补回 observers 才会算出的 BEM 修饰符（theme/size/variant…）
  const synth = tdClassName(node.tag, abs, compScope);
  if (synth) {
    const prev = typeof compScope.className === 'string' ? compScope.className.trim() : '';
    compScope.className = (prev ? prev + ' ' : '') + synth;
  }

  const wxmlPath = abs + '.wxml';
  const ast = ctx.parseWxml ? ctx.parseWxml(wxmlPath) : parse(fs.readFileSync(wxmlPath, 'utf8'));
  // 组件内的 wxs
  for (const w of wxsModules(ast, ctx)) {
    if (w.attrs.module && w.attrs.src) compScope[w.attrs.module] = loadWxs(w.attrs.src, ctx);
  }
  const slots = buildSlots(node.children || [], scope, ctx);
  const prevSlots = ctx.__slots;
  ctx.__slots = slots;
  let inner = '';
  try {
    inner = renderComponentChildren(ast.children || [], compScope, ctx);
  } finally {
    ctx.__slots = prevSlots;
  }

  const cls = classAttr(a, scope);
  const style = a.style ? interpolate(a.style, scope) : '';

  // 离线环境下部分组件模板（t-empty / t-result 等）依赖 wxs 与模板语法渲染不出文本，
  // 会在走查截图里变成一块纯空白。用属性文案兜底，保证「空态」看得见。
  const plain = inner.replace(/<[^>]*>/g, '').replace(/\s+/g, '');
  if (!plain) {
    if (node.tag === 't-skeleton') {
      // 骨架屏本来就该是灰条，空块会让走查误判成「页面坏了」
      inner = '<view class="__skel-line"></view><view class="__skel-line short"></view><view class="__skel-line"></view>';
    } else {
      const label = props.description || props.title || props.content;
      if (typeof label === 'string' && label.trim()) {
        inner = '<view class="__comp-fallback">' + escapeText(label.trim()) + '</view>';
      }
    }
  }

  // t-class / custom-class 是 TDesign 的 externalClasses：真机上会挂到组件内部节点，
  // 离线渲染器至少要把类名带到宿主节点上，否则页面里 .sku-t-avatar 这类样式全部丢失。
  const extCls = a['t-class'] || a['custom-class'];
  const merged = [cls, extCls ? String(interpolate(extCls, scope)) : ''].filter(Boolean).join(' ');
  let attrs = ' class="component ' + escapeAttr(merged) + '"';
  if (style) attrs += ' style="' + escapeAttr(style) + '"';
  return '<' + node.tag + attrs + '>' + inner + '</' + node.tag + '>';
}

/**
 * 收集调用方传给自定义组件的内容，供组件模板里的 <slot> / <slot name="x"> 使用。
 * 带 slot="name" 的子节点进具名槽，其余进默认槽；两者都用「调用方 scope」渲染，
 * 不能落到组件内部 scope（否则 {{item}} 之类的数据会丢）。
 */
function buildSlots(children, scope, ctx) {
  const named = Object.create(null);
  let def = '';
  for (const c of children || []) {
    if (!c) continue;
    if (c.type === 'text') {
      def += renderNodes([c], scope, ctx);
      continue;
    }
    const rawName = c.attrs && c.attrs.slot;
    const html = renderNodes([c], scope, ctx);
    if (rawName) {
      const key = String(interpolate(rawName, scope));
      named[key] = (named[key] || '') + html;
    } else {
      def += html;
    }
  }
  return { default: def, named: named };
}

function renderComponentChildren(nodes, scope, ctx) {
  // 组件模板里可能有 wx:if 链，直接复用 renderNodes
  return renderNodes(nodes, scope, ctx);
}

module.exports = { parse, renderNodes, interpolate, evalExpr, loadWxs, evalInlineWxs, wxsModules, wxsText };
