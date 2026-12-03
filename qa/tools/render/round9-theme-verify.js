/* R9 深色/大字模式真机渲染验证：库存页各截一张，主题/字号类是否真实生效 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (app.globalData && app.globalData.accessToken) { resolve({ ok: true }); return; }
      app.passwordLogin('admin', 'admin123').then(function () { resolve({ ok: true }); })
        .catch(function () { resolve({ ok: false }); });
    });
  });

  await mini.switchTab('/pages/inventory/inventory');
  await new Promise((r) => setTimeout(r, 2500));

  // 基准（浅色）
  await mini.evaluate(function () {
    const app = getApp();
    app.setTheme('light');
    app.globalData.elderMode = false;
  });
  await new Promise((r) => setTimeout(r, 1200));
  let page = await mini.currentPage();
  let d = await page.data();
  console.log('浅色态: uiDark=', d.uiDark, 'elderMode=', d.elderMode, 'items=', (d.inventoryItems || []).length);
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round9-inv-light.png' });

  // 深色
  await mini.evaluate(function () {
    const app = getApp();
    app.setTheme('dark');
  });
  await new Promise((r) => setTimeout(r, 1200));
  d = await page.data();
  console.log('深色态: uiDark=', d.uiDark, 'reduce=', d.reduce);
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round9-inv-dark.png' });

  // 大字关怀（保持深色）
  await mini.evaluate(function () {
    const app = getApp();
    app.globalData.elderMode = true;
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    if (p && p.setData) p.setData({ elderMode: true });
  });
  await new Promise((r) => setTimeout(r, 1200));
  d = await page.data();
  console.log('深色+大字: uiDark=', d.uiDark, 'elderMode=', d.elderMode);
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round9-inv-elder-dark.png' });

  // 恢复浅色 + 关大字（还原环境）
  await mini.evaluate(function () {
    const app = getApp();
    app.setTheme('light');
    app.globalData.elderMode = false;
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    if (p && p.setData) p.setData({ elderMode: false });
  });
  console.log('done, environment restored');
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
