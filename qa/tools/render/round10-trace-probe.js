/* R10 深探：trace 页 loading 卡住的来源（batches / checklist / consumer） */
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

  await mini.navigateTo('/pages/trace/trace');
  // 轮询 10 次 × 1.2s，看 loading 是否最终回落
  let last = null;
  for (let i = 0; i < 10; i++) {
    await new Promise((r) => setTimeout(r, 1200));
    last = await mini.evaluate(function () {
      const pages = getCurrentPages();
      const p = pages[pages.length - 1];
      const d = p.data || {};
      return {
        mode: d.mode, loading: d.loading,
        batchesLoading: d.batchesLoading, checklistLoading: d.checklistLoading,
        batchesLen: (d.batches || []).length, batchesError: d.batchesError,
        consumerLoading: d.consumerLoading || null,
        error: d.error || null,
      };
    });
    if (last.loading === false && last.batchesLoading === false && last.checklistLoading === false) break;
  }
  console.log('final:', JSON.stringify(last));

  // 再看页面上骨架/加载指示是否仍在渲染
  const page = await mini.currentPage();
  for (const sel of ['[class*=loading]', '[class*=skeleton]', 't-skeleton', '[class*=spinner]']) {
    const els = await page.$$(sel);
    console.log('  $$(\'' + sel + '\') =', els.length);
  }
  await mini.screenshot({ path: 'E:/千摊/qa/tools/render/round10-trace-shot.png' }).catch(function () {});
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
