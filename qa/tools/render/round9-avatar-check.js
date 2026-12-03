/* 复核 supplier avatar：t-avatar 组件选择器穿透 + 渲染文本读取 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  await mini.navigateTo('/pages/supplier/supplier');
  await new Promise((r) => setTimeout(r, 3000));
  const page = await mini.currentPage();

  const sup = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const list = (p && p.data && p.data.suppliers) || [];
    return { count: list.length, first: list.length ? list[0].name : '' };
  });
  console.log('supplier 数据:', JSON.stringify(sup));

  // 组件标签选择器
  let els = await page.$$('t-avatar');
  console.log('t-avatar 元素数:', els.length);

  // 穿透组件内部取 slot 文本
  for (let i = 0; i < Math.min(3, els.length); i++) {
    let t = null;
    try { t = await els[i].text(); } catch (e) { t = '[text()失败:' + e.message + ']'; }
    console.log('  t-avatar[' + i + '] text:', JSON.stringify(t));
  }

  // 若组件选择器拿不到，用穿透选择器
  if (!els.length) {
    els = await page.$$('t-avatar >>> .sup-avatar');
    console.log('穿透 .sup-avatar 元素数:', els.length);
    for (let i = 0; i < Math.min(3, els.length); i++) {
      const t = await els[i].text();
      console.log('  穿透[' + i + '] text:', JSON.stringify(t));
    }
  }

  // 兜底：直接查页面内所有含 sup- 的文本节点数据源侧验证
  const expect = sup.first ? sup.first.slice(0, 1) : '';
  console.log('期望首字:', JSON.stringify(expect));
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
