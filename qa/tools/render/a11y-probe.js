// 一次性探针：node a11y-probe.js <render.html> <选择器> —— 打印元素计算样式与有效背景
// 用后即删，不进工作流。用法示例见文末注释。
const { chromium } = require('playwright');
const { pathToFileURL } = require('url');

(async () => {
  const [file, selector] = process.argv.slice(2);
  if (!file || !selector) { console.error('用法: node a11y-probe.js <html路径> <选择器>'); process.exit(2); }
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge', headless: true });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 } });
  await page.goto(pathToFileURL(file).href);
  const el = page.locator(selector).first();
  const info = await el.evaluate((node) => {
    const cs = getComputedStyle(node);
    let n = node, bg = 'rgba(0, 0, 0, 0)', who = '';
    while (n && n !== document.documentElement) {
      const b = getComputedStyle(n).backgroundColor;
      if (b && b !== 'rgba(0, 0, 0, 0)') { bg = b; who = n.tagName + '.' + (n.className || ''); break; }
      n = n.parentElement;
    }
    return {
      color: cs.color, bg, bgFrom: who, cls: String(node.className), tag: node.tagName,
      vOutline: cs.getPropertyValue('--td-button-primary-outline-color'),
      vAvatarContent: cs.getPropertyValue('--td-avatar-content-color'),
      vBrand: cs.getPropertyValue('--td-brand-color'),
      vAnti: cs.getPropertyValue('--td-text-color-anti'),
    };
  });
  console.log(JSON.stringify(info, null, 1));
  await browser.close();
})();
