/**
 * 截图 CLI：把 render 产物渲染成 PNG（375×812），供视觉巡检。
 *   node shot.js                # 全部（默认 2x 缩放）
 *   node shot.js pages__pos__pos
 *   node shot.js --dpi=1        # 一倍像素走查：额外输出 overflowPages / wrapSuspects
 *   node shot.js --scale=1      # --dpi 的别名
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const ROOT = path.resolve(__dirname, '../../..');
const DARK = process.argv.includes('--dark');
const stateArg = (process.argv.find((a) => a.startsWith('--state=')) || '').replace('--state=', '');
const dpiArg = process.argv.find((a) => a.startsWith('--dpi=') || a.startsWith('--scale='));
const DPI = Math.max(1, parseInt(String(dpiArg || '').split('=')[1], 10) || 2);
const ONE_X = DPI === 1;
let dirName = 'render';
if (stateArg) dirName += '-' + stateArg;
if (DARK) dirName += '-dark';
const SRC = path.join(ROOT, 'qa/workflow-20261108', dirName);
const shotsDirName = 'shots' + (dirName !== 'render' ? '-' + dirName.replace('render-', '') : '');
const OUT = path.join(ROOT, 'qa/workflow-20261108', shotsDirName);

/** 折行信号：只统计「叶子文本元素」中高度超过 2 倍行高的数量（>=3 行才算，避免贴边误报）。 */
function wrapProbe() {
  let count = 0;
  const all = document.querySelectorAll('body *');
  for (const el of all) {
    if (el.children.length) continue;
    const text = (el.textContent || '').trim();
    if (!text) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
    if (st.whiteSpace === 'nowrap' || st.whiteSpace === 'pre') continue;
    const lh = parseFloat(st.lineHeight) || parseFloat(st.fontSize) * 1.5 || 0;
    if (!lh) continue;
    const h = el.getBoundingClientRect().height;
    if (h > lh * 2 + 1) count += 1;
  }
  return count;
}

async function main() {
  const only = process.argv.slice(2).filter((a) => !a.startsWith('-'));
  fs.mkdirSync(OUT, { recursive: true });
  const files = fs.readdirSync(SRC).filter((f) => f.endsWith('.html'))
    .filter((f) => !only.length || only.some((o) => f.includes(o)));
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge' });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 }, deviceScaleFactor: DPI });
  const issues = [];
  const overflowPages = [];
  const wrapSuspects = [];
  for (const f of files) {
    const url = 'file:///' + path.join(SRC, f).replace(/\\/g, '/');
    await page.goto(url, { waitUntil: 'load' });
    await page.waitForTimeout(180);
    // 溢出检测：横向越界元素（真机上会截断）
    const overflow = await page.evaluate(() => {
      const bad = [];
      const w = document.documentElement.clientWidth;
      const inScroller = (el) => {
        let p = el.parentElement;
        while (p) {
          if (p.tagName.toLowerCase() === 'scroll-view' && p.hasAttribute('scroll-x')) return true;
          if (p.tagName.toLowerCase() === 'swiper') return true;
          const st = getComputedStyle(p);
          if (st.overflowX === 'auto' || st.overflowX === 'scroll' || st.overflowX === 'hidden') return true;
          p = p.parentElement;
        }
        return false;
      };
      document.querySelectorAll('*').forEach((el) => {
        if (inScroller(el)) return;
        const r = el.getBoundingClientRect();
        if (r.width > 0 && (r.right > w + 1 || r.left < -1)) {
          bad.push({
            tag: el.tagName.toLowerCase(),
            cls: (el.className || '').toString().slice(0, 60),
            left: Math.round(r.left), right: Math.round(r.right), w: Math.round(r.width),
          });
        }
      });
      return bad.slice(0, 12);
    });
    const height = await page.evaluate(() => document.body.scrollHeight);
    const pageScrollW = await page.evaluate(() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth));
    const wrapCount = ONE_X ? await page.evaluate(wrapProbe) : 0;
    const shot = path.join(OUT, f.replace('.html', '.png'));
    await page.screenshot({ path: shot, fullPage: true });
    if (overflow.length || pageScrollW > 376) issues.push({ file: f, pageScrollW, overflow });
    if (ONE_X) {
      if (pageScrollW > 376) overflowPages.push({ file: f, pageScrollW, overflow: pageScrollW - 375 });
      if (wrapCount > 0) wrapSuspects.push({ file: f, count: wrapCount });
    }
    console.log(`[shot] ${f}  h=${height}  overflow=${overflow.length}${ONE_X ? `  wrap=${wrapCount}` : ''}`);
  }
  // 顶层结构：issues 为原有字段（元素 { file, pageScrollW, overflow }）；
  // overflowPages / wrapSuspects 仅在 --dpi=1 走查时输出（ui-gates G-5 读 overflowPages）。
  const out = { dpi: DPI, issues };
  if (ONE_X) {
    out.overflowPages = overflowPages;
    out.wrapSuspects = wrapSuspects;
  }
  fs.writeFileSync(path.join(ROOT, 'qa/workflow-20261108/shot-issues.json'), JSON.stringify(out, null, 2), 'utf8');
  if (ONE_X) console.log(`[shot] dpi=1 overflowPages=${overflowPages.length} wrapSuspects=${wrapSuspects.length}`);
  await browser.close();
}

main().catch((e) => { console.error(e); process.exit(1); });
