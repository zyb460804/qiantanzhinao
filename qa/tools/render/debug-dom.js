/**
 * 调试：打印某元素及其祖先的盒模型，定位横向溢出源头。
 *   node debug-dom.js <pageHtmlBaseName> <selector>
 */
const path = require('path');
const { chromium } = require('playwright');

const ROOT = path.resolve(__dirname, '../../..');
const SRC = path.join(ROOT, 'qa/workflow-20261108/render');

(async () => {
  const [name, sel] = process.argv.slice(2);
  const file = name.endsWith('.html') ? name : name + '.html';
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge' });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });
  await page.goto('file:///' + path.join(SRC, file).replace(/\\/g, '/'), { waitUntil: 'load' });
  await page.waitForTimeout(150);
  const out = await page.evaluate((selector) => {
    const el = document.querySelector(selector);
    if (!el) return 'not found: ' + selector;
    const chain = [];
    let cur = el;
    while (cur && cur !== document.documentElement) {
      const r = cur.getBoundingClientRect();
      const st = getComputedStyle(cur);
      chain.push({
        tag: cur.tagName.toLowerCase(),
        cls: (cur.className || '').toString().slice(0, 50),
        rect: [Math.round(r.left), Math.round(r.width)],
        display: st.display,
        flex: st.flex,
        width: st.width,
        minWidth: st.minWidth,
        overflowX: st.overflowX,
        marginLeft: st.marginLeft,
        position: st.position,
        transform: st.transform === 'none' ? '' : st.transform,
      });
      cur = cur.parentElement;
    }
    return { scrollW: document.body.scrollWidth, chain };
  }, sel);
  console.log(JSON.stringify(out, null, 1));
  await browser.close();
})();
