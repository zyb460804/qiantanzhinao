/* 第 9 轮真实运行时冒烟：
 * ① 登录 → ② 验证 supplier avatar fmt.initial 真实渲染（R8-2 修复验证）
 * ③ 逐页导航冒烟（主 tab + 高频业务页），记录每页是否成功渲染与关键数据非空。
 */
const automator = require('miniprogram-automator');

const PAGES = [
  ['pages/inventory/inventory', 'switchTab'],
  ['pages/advisor/advisor', 'switchTab'],
  ['pages/profile/profile', 'switchTab'],
  ['pages/index/index', 'switchTab'],
  ['pages/finance/finance', 'navigate'],
  ['pages/credit/credit', 'navigate'],
  ['pages/staff/staff', 'navigate'],
  ['pages/preorders/preorders', 'navigate'],
  ['pages/supplier/supplier', 'navigate'],
  ['pages/ops/ops', 'navigate'],
];

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  console.log('[1] connected');

  const loginRes = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (app.globalData && app.globalData.accessToken) {
        resolve({ ok: true, already: true, merchant: app.globalData.merchantName });
        return;
      }
      app.passwordLogin('admin', 'admin123').then(function (data) {
        resolve({ ok: true, merchant: data && data.merchant && data.merchant.name });
      }).catch(function (err) {
        resolve({ ok: false, why: String((err && err.body && (err.body.detail || err.body.message)) || (err && err.type) || err) });
      });
    });
  });
  console.log('[2] login:', JSON.stringify(loginRes));
  if (!loginRes.ok) { await mini.disconnect(); process.exit(2); }

  // 供应商页 avatar 修复验证
  await mini.navigateTo('/pages/supplier/supplier');
  await new Promise((r) => setTimeout(r, 3000));
  let page = await mini.currentPage();
  const sup = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const list = (p && p.data && p.data.suppliers) || [];
    return { count: list.length, first: list.length ? list[0].name : '' };
  });
  const avatars = await page.$$('.sup-avatar');
  let avatarText = null;
  if (avatars.length) avatarText = await avatars[0].text();
  console.log('[3] supplier 数据:', JSON.stringify(sup), '| avatar 渲染:', JSON.stringify(avatarText));
  console.log('[3] avatar 判定:', avatarText && sup.first && avatarText === sup.first.slice(0, 1)
    ? 'PASS（fmt.initial 真实渲染首字）'
    : 'FAIL（期望 ' + JSON.stringify(sup.first && sup.first.slice(0, 1)) + '）');

  // 逐页冒烟
  for (const [route, method] of PAGES) {
    try {
      if (method === 'switchTab') { await mini.switchTab('/' + route); }
      else { await mini.navigateTo('/' + route); }
      await new Promise((r) => setTimeout(r, 2200));
      const p = await mini.currentPage();
      const d = await p.data();
      const errFlag = !!(d.loadError || d.customersError || d.snapshotError || d.wasteError || d.clearanceError);
      console.log('    SMOKE ' + (errFlag ? 'ERR-STATE ' : 'ok        ') + route + ' | keys=' + Object.keys(d || {}).length);
      if (method === 'navigate') { await mini.navigateBack(); await new Promise((r) => setTimeout(r, 600)); }
    } catch (e) {
      console.log('    SMOKE FAIL      ' + route + ' | ' + (e && e.message));
    }
  }

  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
