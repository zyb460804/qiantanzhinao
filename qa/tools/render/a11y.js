/**
 * 文本对比度巡检（WCAG 2.1 AA）
 *   node a11y.js [--dark]
 * 对已渲染的每个页面逐个文本节点计算「前景色 vs 有效背景色」对比度，
 * 阈值：普通文本 4.5:1，大字号（≥18.66px 粗体 或 ≥24px）3:1。
 * 背景为渐变/图片的容器无法取色时，向上继续找纯色底，并在结果里标注 inherited。
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const ROOT = path.resolve(__dirname, '../../..');
const DARK = process.argv.includes('--dark');
const stateArg = (process.argv.find((a) => a.startsWith('--state=')) || '').replace('--state=', '');
let dirName = 'render';
if (stateArg) dirName += '-' + stateArg;
if (DARK) dirName += '-dark';
const SRC = path.join(ROOT, 'qa/workflow-20261108', dirName);

async function main() {
  const files = fs.readdirSync(SRC).filter((f) => f.endsWith('.html')).sort();
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge' });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });
  const all = [];
  for (const f of files) {
    await page.goto('file:///' + path.join(SRC, f).replace(/\\/g, '/'), { waitUntil: 'load' });
    const res = await page.evaluate(() => {
      const parseRgb = (s) => {
        const m = String(s).match(/rgba?\(([^)]+)\)/);
        if (!m) return null;
        const p = m[1].split(',').map((x) => parseFloat(x.trim()));
        return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
      };
      const lum = (c) => {
        const f = (v) => {
          v /= 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
      };
      const ratio = (a, b) => {
        const l1 = lum(a), l2 = lum(b);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };
      const hasGradientOrImage = (st) => /gradient|url\(/.test(st.backgroundImage || '');
      const effBg = (el) => {
        let cur = el;
        let inherited = 0;
        while (cur && cur !== document.documentElement) {
          const st = getComputedStyle(cur);
          const c = parseRgb(st.backgroundColor);
          if (c && c.a > 0.95) return { color: c, inherited };
          if (hasGradientOrImage(st)) return { color: null, inherited, gradient: true };
          if (c && c.a > 0.05) {
            // 半透明底：与父级继续叠加过于复杂，按「不明」处理
            const parent = effBg(cur.parentElement);
            if (parent && parent.color) {
              const mix = (x, y, a) => ({ r: x.r * a + y.r * (1 - a), g: x.g * a + y.g * (1 - a), b: x.b * a + y.b * (1 - a), a: 1 });
              return { color: mix(c, parent.color, c.a), inherited: inherited + 1 };
            }
          }
          cur = cur.parentElement;
          inherited += 1;
        }
        return { color: { r: 255, g: 255, b: 255, a: 1 }, inherited };
      };

      const bad = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode())) {
        const text = (node.nodeValue || '').trim();
        if (!text) continue;
        // 纯装饰性分隔符（·/•/|）不承载语义，不计入 WCAG 文本对比度
        if (/^[·•|\u00b7]+$/.test(text)) continue;
        const el = node.parentElement;
        if (!el) continue;
        const st = getComputedStyle(el);
        if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity) < 0.05) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const fg = parseRgb(st.color);
        if (!fg) continue;
        const bg = effBg(el);
        if (!bg.color) continue;
        let r = ratio(fg, bg.color);
        const size = parseFloat(st.fontSize);
        const bold = (parseInt(st.fontWeight, 10) || 400) >= 700;
        const large = size >= 24 || (bold && size >= 18.66);
        const need = large ? 3 : 4.5;
        if (r < need) {
          bad.push({
            text: text.slice(0, 22),
            cls: (el.className || '').toString().slice(0, 46),
            tag: el.tagName.toLowerCase(),
            size: Math.round(size * 10) / 10,
            bold,
            ratio: Math.round(r * 100) / 100,
            need,
            fg: st.color,
            bg: 'rgb(' + Math.round(bg.color.r) + ',' + Math.round(bg.color.g) + ',' + Math.round(bg.color.b) + ')',
            inheritedBg: bg.inherited,
          });
        }
      }
      // 同一节点只保留最严重的一条
      const seen = new Map();
      for (const b of bad) {
        const k = b.cls + '|' + b.text;
        if (!seen.has(k) || seen.get(k).ratio > b.ratio) seen.set(k, b);
      }
      return [...seen.values()];
    });
    if (res.length) all.push({ page: f.replace('.html', ''), violations: res });
    console.log(`[a11y] ${f.replace('.html', '')}  violations=${res.length}`);
  }
  fs.writeFileSync(
    path.join(ROOT, 'qa/workflow-20261108/a11y' + (DARK ? '-dark' : '') + '.json'),
    JSON.stringify(all, null, 2),
    'utf8'
  );
  const total = all.reduce((s, p) => s + p.violations.length, 0);
  console.log(`\n[a11y] pages=${files.length} pagesWithViolations=${all.length} totalViolations=${total}`);
  await browser.close();
}

main().catch((e) => { console.error(e); process.exit(1); });
