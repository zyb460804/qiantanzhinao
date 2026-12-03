/* 单会话自包含：登录→导航 supplier→等加载→标志+元素+截图 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  const loginRes = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (app.globalData && app.globalData.accessToken) { resolve({ ok: true }); return; }
      app.passwordLogin('admin', 'admin123').then(function () { resolve({ ok: true }); })
        .catch(function (err) { resolve({ ok: false, why: String(err && err.type) }); });
    });
  });
  console.log('login:', JSON.stringify(loginRes));
  if (!loginRes.ok) process.exit(2);

  await mini.navigateTo('/pages/supplier/supplier');
  // 轮询等待 loading=false
  let flags = null;
  for (let i = 0; i < 10; i++) {
    await new Promise((r) => setTimeout(r, 1200));
    flags = await mini.evaluate(function () {
      const pages = getCurrentPages();
      const p = pages[pages.length - 1];
      const d = p.data || {};
      return { path: p.route, loading: d.loading, loadError: d.loadError, n: (d.suppliers || []).length, total: d.supplierTotal };
    });
    if (flags.loading === false) break;
  }
  console.log('flags:', JSON.stringify(flags));
  const page = await mini.currentPage();
  console.log('current page:', page.path);

  for (const sel of ['.supplier-list', '.supplier-card', 't-avatar', '.sup-avatar']) {
    const els = await page.$$(sel);
    console.log('  $$(\'' + sel + '\') =', els.length);
  }
  // 组件穿透读文本
  const av = await page.$$('t-avatar');
  if (av.length) {
    const t = await av[0].text();
    console.log('  t-avatar[0].text():', JSON.stringify(t), '| 期望:', JSON.stringify((flags.n ? '' : '') + '城'));
  }
  // 截图留证
  const shot = await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round9-supplier-shot.png' });
  console.log('screenshot saved:', shot);
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
