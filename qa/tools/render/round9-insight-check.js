/* R9 运行时验证：report/stock-flow（skyline 回退后可正常渲染）+ 拉刷新标志存在 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  const loginRes = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (app.globalData && app.globalData.accessToken) { resolve({ ok: true }); return; }
      app.passwordLogin('admin', 'admin123').then(function () { resolve({ ok: true }); })
        .catch(function (e) { resolve({ ok: false, why: String(e && e.type) }); });
    });
  });
  console.log('login:', JSON.stringify(loginRes));

  // report 页
  await mini.navigateTo('/pkg-insight/report/report');
  await new Promise((r) => setTimeout(r, 3000));
  let p = await mini.currentPage();
  console.log('report path:', p.path);
  let d = await p.data();
  console.log('report: activeTab=', d.activeTab, 'loading=', d.loading, 'loadError=', d.loadError);
  const repNodes = {
    tabs: (await p.$$('.report-tabs, .rp-tabs, [class*=tab]')).length,
    skeleton: (await p.$$('t-skeleton')).length,
  };
  console.log('report nodes:', JSON.stringify(repNodes));

  // stock-flow 页
  await mini.navigateTo('/pkg-insight/stock-flow/stock-flow');
  await new Promise((r) => setTimeout(r, 3000));
  p = await mini.currentPage();
  console.log('stock-flow path:', p.path);
  d = await p.data();
  console.log('stock-flow: items=', (d.items || []).length, 'loading=', d.loading, 'loadError=', d.loadError,
    'startDate=', d.startDate, 'endDate=', d.endDate);

  // pos / voice 两页冒烟
  await mini.navigateBack(); await mini.navigateBack();
  await new Promise((r) => setTimeout(r, 800));
  await mini.navigateTo('/pages/pos/pos');
  await new Promise((r) => setTimeout(r, 3500));
  p = await mini.currentPage();
  d = await p.data();
  console.log('pos: products=', (d.products || []).length, 'loadError=', d.loadError, 'payableText=', d.payableText);

  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
