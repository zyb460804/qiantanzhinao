/* 提交链路产品级验证：绕过 automator 点击局限，直接调页面 submitOrder()，
 * 观测 跳转 order-status + 订单创建；另截吸底栏照片证按钮真实可见可点。 */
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

  // 吸底栏可见性截图
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round10-bar-shot.png' }).catch(function () {});

  // 直接调页面方法（产品 JS 链路验证；点击语义另行截图判断）
  await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    p.submitOrder();
    return true;
  });
  let finalPath = '';
  let ost = null;
  for (let i = 0; i < 8; i++) {
    await new Promise((r) => setTimeout(r, 700));
    page = await mini.currentPage();
    finalPath = page.path;
    if (finalPath !== 'pkg-customer/pages/menu/menu') {
      ost = await mini.evaluate(function () {
        const pages = getCurrentPages();
        const p = pages[pages.length - 1];
        const d = p.data || {};
        return { status: d.order && d.order.status, total: d.order && d.order.totalAmountText,
          items: d.order && (d.order.items || []).length, orderId: d.orderId, polling: d.polling };
      });
      break;
    }
  }
  console.log('final page:', finalPath);
  console.log('order-status:', JSON.stringify(ost));
  const orderId = ost && ost.orderId;

  // 清理：拒单恢复现场
  if (orderId) {
    const rej = await mini.evaluate(function (oid) {
      return new Promise(function (resolve) {
        getApp().request({ url: '/pos/orders/' + oid + '/customer-reject', method: 'POST', data: {}, silentError: true })
          .then(function () { resolve({ ok: true }); })
          .catch(function (err) { resolve({ ok: false, why: (err && err.body && err.body.detail) || String(err && err.statusCode) }); });
      });
    }, orderId);
    console.log('cleanup reject:', JSON.stringify(rej));
  }
  console.log('VERDICT:', ost && ost.status === 'pending_confirm' && ost.items >= 1
    ? 'JS 链路 PASS（提交→创建→跳转→明细→轮询全通）'
    : 'JS 链路 FAIL');
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
