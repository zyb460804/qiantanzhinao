/* 提交失败诊断：点提交 → 观测 submitting/提示 → 查后端最近自助单 → 截图 */
const automator = require('miniprogram-automator');
const STALL = '7wyrwyauv5cr';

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

  await mini.navigateTo('/pkg-customer/pages/menu/menu?code=' + STALL);
  await new Promise((r) => setTimeout(r, 3000));
  let page = await mini.currentPage();
  const addBtn = await page.$$('.cust-add');
  await addBtn[0].tap();
  await new Promise((r) => setTimeout(r, 800));

  const submitBtn = await page.$$('.cust-bar >>> button');
  console.log('submit 按钮:', submitBtn.length);
  const disabled = submitBtn.length ? await submitBtn[0].attribute('disabled') : null;
  console.log('disabled attr:', disabled);

  await submitBtn[0].tap();
  // 连续采样 submitting 与页面路径
  for (let i = 0; i < 6; i++) {
    await new Promise((r) => setTimeout(r, 700));
    const st = await mini.evaluate(function () {
      const pages = getCurrentPages();
      const p = pages[pages.length - 1];
      const d = p.data || {};
      return { path: p.route, submitting: d.submitting, cartCount: d.cartCount,
        loadError: d.loadError, errorMsg: d.errorMsg };
    });
    console.log('t+' + (i + 1) * 700 + 'ms:', JSON.stringify(st));
    if (st.path !== 'pkg-customer/pages/menu/menu') break;
  }
  page = await mini.currentPage();
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round10-submit-shot.png' }).catch(function () {});
  console.log('final page:', page.path);

  // 后端侧：最近的自助单
  const api = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      app.request({ url: '/pos/orders/customer-pending', silentError: true })
        .then(function (d) { resolve({ pending: (d || []).length }); })
        .catch(function (e) { resolve({ err: String(e && e.statusCode) }); });
    });
  });
  console.log('merchant pending orders:', JSON.stringify(api));
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
