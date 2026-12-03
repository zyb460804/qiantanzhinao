// 一次性探针：验证 TDesign 图标字体（family `t`）是否在离线渲染产物中生效
// 用法: node td-font-check.js <render.html>
const { chromium } = require('playwright');
const { pathToFileURL } = require('url');

(async () => {
  const file = process.argv[2];
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge', headless: true });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });
  await page.goto(pathToFileURL(file).href);
  const info = await page.evaluate(async () => {
    await document.fonts.ready;
    const el = document.querySelector('.t-icon-base') || document.querySelector('[class*="t-icon-"]');
    const cs = el ? getComputedStyle(el) : null;
    return {
      fontLoaded_t: document.fonts.check('16px t'),
      iconElFound: !!el,
      fontFamily: cs ? cs.fontFamily : null,
      content: cs ? cs.content : null,
      elClass: el ? String(el.className).slice(0, 60) : null,
    };
  });
  console.log(JSON.stringify(info, null, 1));
  await browser.close();
})();
