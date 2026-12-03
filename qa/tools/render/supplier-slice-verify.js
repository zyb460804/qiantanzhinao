/* 验证 WXML 绑定 {{item.name.slice(0,1)}} 在真实微信运行时的渲染行为。
 * 连接 automator（ws://127.0.0.1:9420），登录后打开供应商列表页读取 .sup-avatar 文本。
 * 只读验证：不写任何业务数据，登录使用文档明示的演示账号 admin/admin123。
 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  console.log('[1] connected to automator');

  // 在 appservice 上下文直接调密码登录（login.js 文档明示演示账号 admin/admin123）
  const loginRes = await mini.evaluate(function () {
    return new Promise(function (resolve) {
      const app = getApp();
      if (!app || !app.passwordLogin) { resolve({ ok: false, why: 'no app.passwordLogin' }); return; }
      app.passwordLogin('admin', 'admin123').then(function (data) {
        resolve({ ok: true, merchant: data && data.merchant && data.merchant.name });
      }).catch(function (err) {
        const why = String((err && err.body && (err.body.detail || err.body.message)) || (err && err.type) || err);
        resolve({ ok: false, why: why });
      });
    });
  });
  console.log('[2] login:', JSON.stringify(loginRes));
  if (!loginRes.ok) { await mini.disconnect(); process.exit(2); }

  // 打开供应商列表页
  await mini.navigateTo('/pages/supplier/supplier');
  await new Promise((r) => setTimeout(r, 2500));
  const page = await mini.currentPage();
  console.log('[3] page path:', page.path);

  // 读取页面数据（确认列表有数据行、期望首字是什么）
  const dataRes = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const page = pages[pages.length - 1];
    const list = (page && page.data && page.data.suppliers) || [];
    return {
      count: list.length,
      first3: list.slice(0, 3).map((s) => s.name),
    };
  });
  console.log('[4] suppliers data:', JSON.stringify(dataRes));

  // 读取渲染产物：.sup-avatar 的文本即 {{item.name.slice(0,1)}} 的真实输出
  const els = await page.$$('.sup-avatar');
  console.log('[5] .sup-avatar element count:', els.length);
  const rendered = [];
  for (let i = 0; i < Math.min(3, els.length); i++) {
    const t = await els[i].text();
    rendered.push(t);
    console.log('    avatar[' + i + '] rendered text = ' + JSON.stringify(t));
  }

  const names = dataRes.first3 || [];
  if (els.length >= 1 && names.length >= 1) {
    const expect = String(names[0]).slice(0, 1);
    const actual = rendered[0];
    const verdict = (actual === expect)
      ? 'slice 渲染正常（真实运行时支持该方法调用）'
      : '渲染与期望不符：期望 ' + JSON.stringify(expect) + '，实际 ' + JSON.stringify(actual)
        + ' —— 方法调用在 WXML 绑定中不生效，首字徽标渲染为空/异常';
    console.log('[6] VERDICT:', verdict);
  } else {
    console.log('[6] VERDICT: 无法判定（无数据行或无元素）');
  }
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => {
  console.error('[ERR]', e && e.message);
  process.exit(1);
});
