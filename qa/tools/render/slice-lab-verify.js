/* slice-lab 实证：读取两行绑定文本，判定 WXML 是否支持 .slice() 方法调用。 */
const automator = require('miniprogram-automator');

async function main() {
  const mini = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9421' });
  const page = await mini.currentPage();
  console.log('page:', page.path);

  // 等编译渲染稳定
  await new Promise((r) => setTimeout(r, 3000));

  const rows = await page.$$('.row');
  console.log('row count:', rows.length);
  const texts = [];
  for (const el of rows) texts.push(await el.text());
  texts.forEach((t, i) => console.log('row[' + i + '] rendered:', JSON.stringify(t)));

  const sliceRow = texts[0] || '';
  const plainRow = texts[1] || '';
  const expect = '王';
  console.log('[VERDICT]');
  console.log('  slice 绑定渲染 =', JSON.stringify(sliceRow));
  console.log('  直取绑定渲染 =', JSON.stringify(plainRow));
  if (sliceRow.indexOf(expect) >= 0) {
    console.log('  => 真实运行时支持 {{str.slice(0,1)}}，supplier 页首字徽标不受影响');
  } else {
    console.log('  => 真实运行时方法调用不生效：slice 绑定未渲染出首字，supplier/supplier-detail 页 avatar 徽标为空');
  }
  await mini.disconnect();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e && e.message); process.exit(1); });
