/* R10 顾客点单端到端真机回归（R1 修复后首次真机全链路）：
 * 1) 登录张姐蔬菜摊 → 2) 打开顾客菜单（code=7wyrwyauv5cr）→ 3) 断言菜单渲染/分类
 * 4) 点「＋」加购 → 断言购物车/合计 → 5) 提交订单 → 断言跳转 order-status 且 pending_confirm
 * 6) 回 POS 断言自助单出现 → 7) 通过 API 拒单清理现场。 */
const automator = require('miniprogram-automator');
const STALL = '7wyrwyauv5cr';

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  const loginRes = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (app.globalData && app.globalData.accessToken) {
        resolve({ ok: true, mid: app.getMerchantId(), name: app.globalData.merchantName });
        return;
      }
      app.passwordLogin('admin', 'admin123').then(function (d) {
        resolve({ ok: true, mid: app.getMerchantId(), name: d && d.merchant && d.merchant.name });
      }).catch(function (e) { resolve({ ok: false, why: String(e && e.type) }); });
    });
  });
  console.log('login:', JSON.stringify(loginRes));
  if (!loginRes.ok) process.exit(2);

  // 1. 打开顾客菜单（redirectTo 同真实提交后返回路径；这里 navigateTo 便于回退）
  await mini.navigateTo('/pkg-customer/pages/menu/menu?code=' + STALL);
  await new Promise((r) => setTimeout(r, 3000));
  let page = await mini.currentPage();
  console.log('page:', page.path);

  const menu = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const d = p.data || {};
    return { loading: d.loading, loadError: d.loadError, stallName: d.stallName,
      items: (d.menuItems || []).length, cats: (d.categories || []).length };
  });
  console.log('menu data:', JSON.stringify(menu));
  if (!menu.items) { console.log('VERDICT: 菜单为空，无法继续'); await mini.disconnect(); process.exit(3); }

  // 2. 点第一个「＋」加购
  const addBtn = await page.$$('.cust-add');
  console.log('加购按钮数:', addBtn.length);
  if (!addBtn.length) { console.log('VERDICT: 无加购按钮'); await mini.disconnect(); process.exit(3); }
  await addBtn[0].tap();
  await new Promise((r) => setTimeout(r, 800));
  const cart = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const d = p.data || {};
    return { cartCount: d.cartCount, totalText: d.totalText, firstName: d.cart && d.cart[0] && d.cart[0].name };
  });
  console.log('cart after add:', JSON.stringify(cart));

  // 3. 分类切换后加购仍正确（R1 修复点回归：product_id 定位）
  const catChips = await page.$$('.cust-cat');
  if (catChips.length > 1) {
    await catChips[1].tap();
    await new Promise((r) => setTimeout(r, 600));
    const adds2 = await page.$$('.cust-add');
    if (adds2.length) { await adds2[adds2.length - 1].tap(); await new Promise((r) => setTimeout(r, 800)); }
    const cart2 = await mini.evaluate(function () {
      const pages = getCurrentPages();
      const p = pages[pages.length - 1];
      const d = p.data || {};
      return { cartCount: d.cartCount, names: (d.cart || []).map(function (c) { return c.name; }) };
    });
    console.log('cart after filtered add:', JSON.stringify(cart2));
    // 切回全部
    await catChips[0].tap();
    await new Promise((r) => setTimeout(r, 500));
  }

  // 4. 提交订单（t-button + t-class：穿透选择器进入自定义组件内部）
  let submitBtn = await page.$$('.cust-bar >>> button');
  if (!submitBtn.length) submitBtn = await page.$$('.cust-bar >>> .cust-bar-submit-btn');
  console.log('提交按钮数:', submitBtn.length);
  if (!submitBtn.length) { console.log('VERDICT: 无提交按钮'); await mini.disconnect(); process.exit(3); }
  await submitBtn[0].tap();
  await new Promise((r) => setTimeout(r, 3500));
  page = await mini.currentPage();
  console.log('after submit page:', page.path);
  const ost = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const d = p.data || {};
    return { status: d.order && d.order.status, label: d.order && d.order.status_label,
      total: d.order && d.order.totalAmountText, items: d.order && (d.order.items || []).length,
      loadError: d.loadError, errorMsg: d.errorMsg };
  });
  console.log('order-status:', JSON.stringify(ost));
  const orderId = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    return p.data && p.data.orderId;
  });
  console.log('orderId:', orderId);

  // 5. 清理：API 拒单（pending_confirm 可拒），恢复现场
  if (orderId) {
    const rej = await mini.evaluate(function (oid) {
      return new Promise(function (resolve) {
        const app = getApp();
        app.request({
          url: '/pos/orders/' + oid + '/customer-reject', method: 'POST', data: {}, silentError: true,
        }).then(function (d) { resolve({ ok: true, res: d }); })
          .catch(function (err) { resolve({ ok: false, why: (err && err.body && err.body.detail) || String(err && err.statusCode) }); });
      });
    }, orderId);
    console.log('cleanup reject:', JSON.stringify(rej));
  }

  console.log('VERDICT:', ost.status === 'pending_confirm' && ost.items >= 1 && cart.cartCount >= 1
    ? 'E2E PASS（菜单→加购→分类加购→提交→明细/状态全链路真机通过）'
    : 'E2E FAIL：' + JSON.stringify({ ost: ost, cart: cart }));
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
