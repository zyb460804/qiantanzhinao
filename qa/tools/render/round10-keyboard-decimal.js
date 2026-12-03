/* 决定性验证：真机上直接驱动 pos 页 onKeyboardInput 序列，观察购物车数量 */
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

  await mini.navigateTo('/pages/pos/pos');
  await new Promise((r) => setTimeout(r, 3500));
  let page = await mini.currentPage();

  // 加一个商品进购物车（tap 第一个商品卡）
  const cards = await page.$$('.product-grid-card');
  console.log('商品卡数:', cards.length);
  if (!cards.length) { console.log('无可售商品'); await mini.disconnect(); process.exit(3); }
  await cards[0].tap();
  await new Promise((r) => setTimeout(r, 1200));

  const name = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const c = p.data.cart && p.data.cart[0];
    return c ? { name: c.product_name, qty: c.quantity, max: c.max_qty } : null;
  });
  console.log('初始购物车:', JSON.stringify(name));

  // 序列1：1 → . → 5（期望 1.5）
  await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    ['1', '.', '5'].forEach(function (ch) { p.onKeyboardInput({ detail: { value: ch } }); });
    return true;
  });
  let qty = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    return p.data.cart[0].quantity;
  });
  console.log('序列 1·.·5 →', qty, qty === 1.5 ? 'PASS' : 'FAIL（期望 1.5）');

  // 复位：清空后重输 0 → . → 5（期望 0.5）
  await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    p.onKeyboardClear();
    ['0', '.', '5'].forEach(function (ch) { p.onKeyboardInput({ detail: { value: ch } }); });
    return true;
  });
  qty = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    return p.data.cart[0].quantity;
  });
  console.log('清空后 0·.·5 →', qty, qty === 0.5 ? 'PASS' : 'FAIL（期望 0.5）');

  // 复位：清空后先 . 再 5（期望 0.5）
  await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    p.onKeyboardClear();
    ['.', '5'].forEach(function (ch) { p.onKeyboardInput({ detail: { value: ch } }); });
    return true;
  });
  qty = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    return p.data.cart[0].quantity;
  });
  console.log('清空后 ··5 →', qty, qty === 0.5 ? 'PASS' : 'FAIL（期望 0.5）');

  // 清理购物车
  await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    p.onKeyboardClear();
    return true;
  });
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
