/* 深挖 supplier 页渲染分支：读取 loading/loadError/supplierTotal 标志与容器节点存在性 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  const stack = await mini.pageStack();
  console.log('page stack:', JSON.stringify(stack.map((p) => p.path)));
  const page = await mini.currentPage();
  console.log('current:', page.path);

  const flags = await mini.evaluate(function () {
    const pages = getCurrentPages();
    const p = pages[pages.length - 1];
    const d = p.data || {};
    return {
      loading: d.loading, loadError: d.loadError, loadMoreError: d.loadMoreError,
      suppliersLen: (d.suppliers || []).length, supplierTotal: d.supplierTotal,
      searchKeyword: d.searchKeyword, selectedCategory: d.selectedCategory || null,
    };
  });
  console.log('flags:', JSON.stringify(flags));

  for (const sel of ['.supplier-list', '.supplier-card', 't-avatar', 't-skeleton', 't-empty', '.sup-overview-board']) {
    try {
      const els = await page.$$(sel);
      console.log('  $$(\'' + sel + '\') =', els.length);
    } catch (e) {
      console.log('  $$(\'' + sel + '\') ERR:', e.message);
    }
  }
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
