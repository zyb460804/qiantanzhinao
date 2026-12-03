/**
 * 局部截图：node shot-clip.js <htmlBaseName> <x> <y> <w> <h> [outName]
 * 用于放大检查某一块区域（hero / 卡片 / 底部栏等）。
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const ROOT = path.resolve(__dirname, '../../..');
const SRC = path.join(ROOT, 'qa/workflow-20261108/render');
const OUT = path.join(ROOT, 'qa/workflow-20261108/shots');

(async () => {
  const [name, x = '0', y = '0', w = '375', h = '420', outName] = process.argv.slice(2);
  const file = name.endsWith('.html') ? name : name + '.html';
  const browser = await chromium.launch({ channel: process.env.PW_CHANNEL || 'msedge' });
  const page = await browser.newPage({ viewport: { width: 375, height: 812 }, deviceScaleFactor: 3 });
  await page.goto('file:///' + path.join(SRC, file).replace(/\\/g, '/'), { waitUntil: 'load' });
  await page.waitForTimeout(200);
  const out = path.join(OUT, (outName || name + '-clip') + '.png');
  await page.screenshot({
    path: out,
    clip: { x: Number(x), y: Number(y), width: Number(w), height: Number(h) },
  });
  console.log(out);
  await browser.close();
})();
