#!/usr/bin/env node
/**
 * 正文可读性审计（v9）
 * ------------------------------------------------------------------
 * 微信设计指南：正文 ≥28rpx（14px @375），行高 1.4–1.6。
 * 但「所有文本都必须 ≥14px」是错误的一刀切：角标、序号、单位后缀、
 * 时间戳这类 ≤8 字的元信息用 11–13px 是行业惯例，强行放大会毁掉版面密度。
 *
 * 本工具的判据因此分两层：
 *   TY-1 成句文字（去空白后 >8 字符，且非纯数字/时间/单位）不得 <14px；
 *   TY-2 正文行高倍率应落在 1.4–1.6（单行标题、大数字、按钮文字豁免）。
 *
 * 依赖渲染产物：qa/workflow-20261108/render/*.html（node build.js 生成）
 *
 * 用法：
 *   node qa/tools/type-audit.js              # 人读
 *   node qa/tools/type-audit.js --json       # 机器读
 *   node qa/tools/type-audit.js --strict     # 有违规时 exit 1
 *   node qa/tools/type-audit.js --dir=render-v9 --file=pos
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
const args = process.argv.slice(2);
const arg = (k, d) => {
  const a = args.find((x) => x.startsWith('--' + k + '='));
  return a ? a.slice(k.length + 3) : d;
};
const DIR = arg('dir', 'render');
const FILE = arg('file', '');
const SRC = path.join(ROOT, 'qa', 'workflow-20261108', DIR);
const MIN_PX = 14;   // 28rpx
const SENTENCE_MIN = 8;
// 组件演示页会刻意展示各种排版变体（紧凑标题、跑马灯单行文本），
// 不该用业务正文规范去卡它；其余 33 页一律判定。
const EXCLUDE_PAGES = ['styleguide'];

(async () => {
  if (!fs.existsSync(SRC)) {
    console.error('找不到渲染产物：' + SRC + '\n请先 cd qa/tools/render && node build.js');
    process.exit(2);
  }
  const files = fs.readdirSync(SRC).filter((f) => f.endsWith('.html')
    && (!FILE || f.includes(FILE))
    && !EXCLUDE_PAGES.some((x) => f.includes(x)));
  const browser = await launchBrowser();
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });

  const pages = [];
  let totalText = 0, smallText = 0, sentenceBad = 0, lhBad = 0;

  for (const f of files) {
    await page.goto('file:///' + path.join(SRC, f).replace(/\\/g, '/'), { waitUntil: 'load' });
    const r = await page.evaluate(({ MIN_PX, SENTENCE_MIN }) => {
      const isMeta = (t) => {
        const s = t.replace(/\s+/g, '');
        if (s.length <= SENTENCE_MIN) return true;
        // 纯数字 / 金额 / 时间 / 百分比 / 单位串不是正文句子
        if (/^[\d\s.,:¥￥%／/\-—+()（）a-zA-Z°℃kg斤元角分天月日时分秒]*$/.test(s)) return true;
        return false;
      };
      const bad = [], lh = [];
      let t = 0, s = 0;
      document.querySelectorAll('*').forEach((el) => {
        if (el.children.length) return;
        const txt = (el.innerText || '').trim();
        if (!txt) return;
        t++;
        const cs = getComputedStyle(el);
        const fs = parseFloat(cs.fontSize);
        if (fs < MIN_PX) {
          s++;
          if (!isMeta(txt)) {
            bad.push({ cls: String(el.className).split(/\s+/).slice(0, 2).join(' ').slice(0, 34), fs, text: txt.slice(0, 26) });
          }
        }
        // 行高：只看有换行压力的多行正文，单行大数字/标题不判
        const num = parseFloat(cs.lineHeight);
        const ratio = num && cs.lineHeight !== 'normal' ? num / fs : 0;
        if (ratio && ratio < 1.38 && fs >= MIN_PX && txt.length > 12) {
          lh.push({ cls: String(el.className).split(/\s+/).slice(0, 2).join(' ').slice(0, 30), ratio: +ratio.toFixed(2), text: txt.slice(0, 22) });
        }
      });
      return { t, s, bad: bad.slice(0, 10), badN: bad.length, lh: lh.slice(0, 6), lhN: lh.length };
    }, { MIN_PX, SENTENCE_MIN });
    totalText += r.t; smallText += r.s; sentenceBad += r.badN; lhBad += r.lhN;
    if (r.badN || r.lhN) pages.push({
      file: f.replace('.html', '').replace('__', '/'),
      small: r.s, total: r.t, sentenceBad: r.badN, lhBad: r.lhN,
      sample: r.bad, lhSample: r.lh,
    });
  }
  await browser.close();

  const summary = {
    'TY-1 成句正文下限': {
      status: sentenceBad ? 'FAIL' : 'PASS',
      minPx: MIN_PX,
      totalText,
      underMin: smallText,
      underMinPct: totalText ? +((smallText / totalText) * 100).toFixed(1) : 0,
      violations: sentenceBad,
    },
    'TY-2 正文行高': { status: lhBad ? 'WARN' : 'PASS', violations: lhBad },
    pages: pages.map((p) => ({ file: p.file, small: p.small, total: p.total, sentenceBad: p.sentenceBad, lhBad: p.lhBad, sample: p.sample.slice(0, 3), lhSample: p.lhSample.slice(0, 2) })),
  };

  if (args.includes('--json')) {
    console.log(JSON.stringify(summary, null, 1));
  } else {
    console.log('正文可读性审计（v9）  成句文字 ≥' + MIN_PX + 'px / 28rpx');
    console.log('='.repeat(66));
    const a = summary['TY-1 成句正文下限'];
    console.log(`[${a.status}] 文本块 ${a.totalText} 个；<${MIN_PX}px 共 ${a.underMin} 个（${a.underMinPct}%，短元信息允许）；成句文字违规 ${a.violations} 处`);
    console.log(`[${summary['TY-2 正文行高'].status}] 行高 <1.38 的成句正文 ${lhBad} 处（演示页 styleguide 已豁免）`);
    console.log('\n问题页');
    for (const p of pages.sort((a, b2) => b2.sentenceBad - a.sentenceBad).slice(0, 14)) {
      console.log(`  ${String(p.sentenceBad).padStart(3)} 成句违规 / ${String(p.lhBad).padStart(2)} 行高  ${p.file}`);
      for (const x of p.sample.slice(0, 2)) console.log(`        ${x.fs}px  .${x.cls}  「${x.text}」`);
    }
    console.log('='.repeat(66));
    console.log('结论：' + (sentenceBad ? '存在成句正文过小' : '成句正文全部达标'));
  }
  if (args.includes('--strict') && sentenceBad) process.exit(1);
})().catch((e) => { console.error(e); process.exit(2); });
