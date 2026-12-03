// 一次性探针：连接 IDE CDP(9222)，列出 targets 并对小程序页面 webview 截图
// 用法: node cdp-shot.js <输出目录> [pageName过滤]
const { chromium } = require('playwright');
const { mkdirSync } = require('fs');
const { join } = require('path');

(async () => {
  const outDir = process.argv[2] || 'E:/千摊/qa/redesign-v6-20261116/shots';
  const filter = process.argv[3] || '';
  mkdirSync(outDir, { recursive: true });
  const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
  const pages = [];
  for (const ctx of browser.contexts()) pages.push(...ctx.pages());
  for (const pg of pages) {
    const u = pg.url();
    const m = u.match(/pageName=([^&]+)/);
    const name = m ? m[1].replace(/\//g, '__') : u.slice(-40).replace(/[^\w-]/g, '_');
    console.log('target:', u.slice(0, 90));
    if (filter && !(m && m[1].includes(filter))) continue;
    if (!/pageName=/.test(u)) continue;
    try {
      await pg.waitForTimeout(1200);
      await pg.screenshot({ path: join(outDir, `real-${name}.png`), fullPage: false });
      console.log('  saved real-' + name + '.png');
    } catch (e) { console.log('  fail:', e.message.slice(0, 80)); }
  }
  await browser.close();
})();
