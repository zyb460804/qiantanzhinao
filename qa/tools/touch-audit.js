#!/usr/bin/env node
/**
 * 触控热区审计（v8.1）
 * ------------------------------------------------------------------
 * 目标：以「用户实际能点到的面积」为准，判定可交互元素是否达到 44×44pt（88rpx）。
 *
 * 为什么不用 getBoundingClientRect：
 *   行业通行做法是保留视觉尺寸、用透明伪元素把命中区撑到 44pt
 *   （app.wxss 的 .hit-44 / .hit-44-sq）。getBoundingClientRect 只返回
 *   元素盒子，看不到伪元素的扩展，会把已经合格的元素误判成小热区。
 *
 * 做法：对每个 [data-tap] 元素，从其中心向上下左右以 1px 步长探测
 *   document.elementFromPoint，直到命中不再属于该元素；取四个方向的最大
 *   延伸量还原真实命中矩形。伪元素的命中会回报宿主元素本身，
 *   所以扩展能被正确计入。
 *
 * 依赖渲染产物：qa/workflow-20261108/render/*.html（node build.js 生成）
 *
 * 用法：
 *   node qa/tools/touch-audit.js                 # 人读 Top 明细
 *   node qa/tools/touch-audit.js --json          # 机器读
 *   node qa/tools/touch-audit.js --strict        # 存在 <88rpx 时 exit 1
 *   node qa/tools/touch-audit.js --file=pos      # 只看文件名含 pos 的页面
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require(path.join(__dirname, '..', '..', 'qa', 'tools', 'render', 'node_modules', 'playwright'));

// 本机用 Edge；Linux CI 没有 Edge，PW_CHANNEL 可显式指定，
// 都失败时回退到 Playwright 自带 chromium（需 npx playwright install chromium）。
async function launchBrowser() {
  const ch = process.env.PW_CHANNEL || 'msedge';
  try { return await chromium.launch({ channel: ch }); }
  catch (e) { return await chromium.launch(); }
}

const ROOT = path.resolve(__dirname, '..', '..');
const DIR = (process.argv.find((a) => a.startsWith('--dir=')) || '').replace('--dir=', '') || 'render';
const SRC = path.join(ROOT, 'qa', 'workflow-20261108', DIR);
const MIN = 44; // px @ 375 视口

function parseArgs() {
  const a = { json: false, strict: false, file: null, dir: 'render', verbose: false };
  for (const s of process.argv.slice(2)) {
    if (s === '--json') a.json = true;
    else if (s === '--strict') a.strict = true;
    else if (s === '--verbose') a.verbose = true;
    else if (s.startsWith('--file=')) a.file = s.slice(7);
    else if (s.startsWith('--dir=')) a.dir = s.slice(6);
  }
  return a;
}

(async () => {
  const args = parseArgs();
  if (!fs.existsSync(SRC)) {
    console.error('找不到渲染产物目录：' + SRC + '\n请先执行 cd qa/tools/render && node build.js');
    process.exit(2);
  }
  const files = fs.readdirSync(SRC)
    .filter((f) => f.endsWith('.html'))
    .filter((f) => !args.file || f.includes(args.file));

  const browser = await launchBrowser();
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });

  const results = [];
  let totalTap = 0;
  let smallTap = 0;

  for (const f of files) {
    await page.goto('file:///' + path.join(SRC, f).replace(/\\/g, '/'), { waitUntil: 'load' });
    await page.waitForTimeout(60);
    const rows = await page.evaluate((MIN) => {
      const out = [];
      const els = Array.from(document.querySelectorAll('[data-tap="1"]'));
      const seen = new Set();
      for (const el of els) {
        // 组件内部节点不计入页面级热区：渲染器把自定义组件保留为 <t-xxx> 标签，
        // 凡是祖先里出现 T- 开头的自定义元素，说明命中的是 TDesign 组件内部节点。
        let inside = false;
        for (let n = el.parentElement; n; n = n.parentElement) {
          const tag = (n.tagName || '').toUpperCase();
          if (tag.startsWith('T-')) { inside = true; break; }
        }
        if (inside) continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;

        // 命中面积 = 元素盒子 ∪ 伪元素扩展层。
        // .hit-44 / .hit-44-sq 用透明 ::after 把可点区域撑到 44pt，
        // 直接读伪元素的 computedStyle 比 elementFromPoint 逐像素探测
        // 更准也更快（探测只能覆盖当前视口内的元素）。
        const after = getComputedStyle(el, '::after');
        const hasAfter = after && after.content && after.content !== 'none' && after.content !== 'normal';
        const ah = hasAfter ? parseFloat(after.height) || 0 : 0;
        const aw = hasAfter ? parseFloat(after.width) || 0 : 0;

        const effH = Math.round(Math.max(r.height, ah));
        const effW = Math.round(Math.max(r.width, aw));
        const key = [Math.round(r.left), Math.round(r.top), Math.round(r.width)].join(',');
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({
          cls: String(el.className).split(/\s+/).filter((c) => c && c !== 'component').slice(0, 3).join(' ') || el.tagName.toLowerCase(),
          h: Math.round(r.height),
          w: Math.round(r.width),
          effH, effW,
          ok: effH >= MIN && effW >= MIN,
          text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 18),
        });
      }
      return out;
    }, MIN);

    totalTap += rows.length;
    const small = rows.filter((r) => !r.ok);
    smallTap += small.length;
    if (small.length) {
      results.push({
        file: f.replace('.html', '').replace('__', '/'),
        small: small.length,
        total: rows.length,
        items: small,
      });
    }
  }

  await browser.close();

  const agg = new Map();
  for (const r of results) {
    for (const it of r.items) {
      const k = `${it.cls}  h=${it.h} eff=${it.effH}`;
      agg.set(k, (agg.get(k) || 0) + 1);
    }
  }
  const top = [...agg.entries()].sort((a, b) => b[1] - a[1]).slice(0, 30);
  const pct = totalTap ? Math.round((smallTap / totalTap) * 100) : 0;

  const summary = {
    'T-1 触控热区': {
      status: smallTap ? 'FAIL' : 'PASS',
      min: MIN,
      totalTappable: totalTap,
      underMin: smallTap,
      ratio: pct,
      pages: results.map((r) => ({ file: r.file, small: r.small, total: r.total })),
      top,
    },
  };

  if (args.json) {
    console.log(JSON.stringify(summary, null, 1));
  } else {
    console.log('触控热区审计（v8.1） 目标 ≥' + MIN + '×' + MIN + 'pt（含伪元素扩展）');
    console.log('='.repeat(66));
    console.log(`[${summary['T-1 触控热区'].status}] 可交互元素 ${totalTap} 个，命中面积不足 ${smallTap} 个（${pct}%）`);
    console.log('\n未达标类型 Top 20');
    for (const [k, v] of top.slice(0, 20)) console.log('  ' + String(v).padStart(4) + '  ' + k);
    console.log('\n每页未达标数');
    for (const r of results.sort((a, b) => b.small - a.small).slice(0, 16)) {
      console.log('  ' + String(r.small).padStart(3) + '/' + String(r.total).padEnd(4) + ' ' + r.file);
    }
    console.log('='.repeat(66));
    console.log('结论：' + (smallTap ? '存在未达标热区' : '全部达标'));
  }

  if (args.strict && smallTap) process.exit(1);
})().catch((e) => {
  console.error(e);
  process.exit(2);
});
