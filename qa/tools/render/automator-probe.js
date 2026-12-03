/* automator 连通性探针：只读查询当前页面栈与首页 data 顶层键，判断 evaluate 通道是否可用。 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9420' });
  console.log('[1] connected');

  // 轻量命令先探通道
  const sys = await mini.systemInfo();
  console.log('[2] systemInfo ok:', sys.platform, sys.SDKVersion);

  const stack = await mini.pageStack();
  console.log('[3] page stack:', JSON.stringify(stack.map((p) => p.path)));

  const page = await mini.currentPage();
  console.log('[4] current page:', page.path);

  const data = await page.data();
  console.log('[5] current page data keys:', Object.keys(data || {}).slice(0, 20).join(','));

  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => {
  console.error('[ERR]', e && e.message);
  process.exit(1);
});
