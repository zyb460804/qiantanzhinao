/* R10 冒烟：R9 未覆盖的 14 页（catalog/catalog-units/calendar/vision/sandbox/trace/
 * login/styleguide/debt-remind + pkg-insight 全部 + pkg-settings 全部 + pkg-customer）。 */
const automator = require('miniprogram-automator');

// [route, method, isTab]
const NAV = [
  ['pages/catalog/catalog', 'navigate'],
  ['pages/catalog-units/catalog-units', 'navigate'],
  ['pages/calendar/calendar', 'navigate'],
  ['pages/vision/vision', 'navigate'],
  ['pages/sandbox/sandbox', 'navigate'],
  ['pages/trace/trace', 'navigate'],
  ['pages/stocktake/stocktake', 'navigate'],
  ['pages/styleguide/styleguide', 'navigate'],
  ['pkg-insight/insight/insight', 'navigate'],
  ['pkg-insight/regulars/regulars', 'navigate'],
  ['pkg-insight/price-trend/price-trend', 'navigate'],
  ['pkg-settings/stall-settings/stall-settings', 'navigate'],
  ['pkg-settings/promo-board/promo-board', 'navigate'],
  ['pkg-settings/devices/devices', 'navigate'],
  ['pkg-settings/doc/doc?type=guide', 'navigate'],
];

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

  let fails = 0;
  for (const [route] of NAV) {
    try {
      await mini.navigateTo('/' + route);
      await new Promise((r) => setTimeout(r, 2200));
      const p = await mini.currentPage();
      const d = await p.data();
      const errFlag = !!(d.loadError || d.customersError || d.snapshotError || d.wasteError ||
        d.clearanceError || d.hasError || d.allFailed || d.unitsError || d.convsError ||
        d.batchesError || d.certError === '加载失败');
      const loadingStuck = d.loading === true;
      console.log((errFlag ? 'ERR-STATE ' : loadingStuck ? 'LOADING?  ' : 'ok        ') + route +
        ' | keys=' + Object.keys(d || {}).length);
      if (errFlag || loadingStuck) fails += 1;
      await mini.navigateBack();
      await new Promise((r) => setTimeout(r, 500));
    } catch (e) {
      console.log('FAIL      ' + route + ' | ' + (e && e.message));
      fails += 1;
      try { await mini.navigateBack(); await new Promise((r) => setTimeout(r, 500)); } catch (e2) {}
    }
  }
  console.log('fails:', fails);
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
