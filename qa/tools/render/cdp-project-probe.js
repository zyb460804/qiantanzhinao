/* CDP 探针：连到开发者工具项目窗口（electron-project-lite），读取可见弹窗/按钮文本，
 * 判断 appservice 被什么阻塞（信任弹窗 / 登录二维码 / 编译错误面板）。只读。 */
const WebSocket = require('ws');
const http = require('http');

function getList() {
  return new Promise((resolve, reject) => {
    http.get('http://127.0.0.1:9222/json', (res) => {
      let body = '';
      res.on('data', (c) => (body += c));
      res.on('end', () => resolve(JSON.parse(body)));
    }).on('error', reject);
  });
}

async function main() {
  const targets = await getList();
  const proj = targets.find((t) => t.url.indexOf('projectpath') >= 0 && t.type === 'page');
  if (!proj) { console.log('no project target'); process.exit(1); }
  console.log('target:', proj.id, proj.title);
  const ws = new WebSocket(proj.webSocketDebuggerUrl, { maxPayload: 10 * 1024 * 1024 });
  let seq = 0;
  const pending = new Map();
  ws.on('message', (raw) => {
    const msg = JSON.parse(raw);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
  });
  const send = (method, params) => new Promise((resolve) => {
    const id = ++seq;
    pending.set(id, resolve);
    ws.send(JSON.stringify({ id, method, params }));
  });
  const evalJs = async (expr) => {
    const r = await send('Runtime.evaluate', {
      expression: expr,
      returnByValue: true,
      awaitPromise: false,
    });
    if (r.result && r.result.exceptionDetails) return { error: JSON.stringify(r.result.exceptionDetails).slice(0, 300) };
    return r.result ? r.result.result : null;
  };

  await new Promise((r) => ws.on('open', r));
  const info = await evalJs('({title: document.title, url: location.href.slice(0,80)})');
  console.log('window:', JSON.stringify(info));

  // 收集可见的弹窗文本与按钮（宽高>0 的元素）
  const snapshot = await evalJs(`(() => {
    const out = [];
    document.querySelectorAll('button, .btn, [class*=dialog], [class*=modal], [class*=confirm], [class*=trust], [class*=login]').forEach((el) => {
      const r = el.getBoundingClientRect();
      const txt = (el.innerText || '').trim().slice(0, 60);
      if (r.width > 0 && r.height > 0 && txt) out.push({ tag: el.tagName, cls: String(el.className).slice(0, 40), txt: txt });
    });
    return out.slice(0, 25);
  })()`);
  console.log('visible dialogs/buttons:', JSON.stringify(snapshot, null, 1).slice(0, 2000));

  // 看编译错误面板与控制台报错摘要
  const errPanel = await evalJs(`(() => {
    const t = document.body.innerText || '';
    const hit = t.split('\\n').filter((l) => /error|错误|失败|trust|信任|登录|二维码|login/i.test(l)).slice(0, 12);
    return hit;
  })()`);
  console.log('window text lines of interest:', JSON.stringify(errPanel, null, 1).slice(0, 1500));
  ws.close();
  process.exit(0);
}

main().catch((e) => { console.error('[ERR]', e.message); process.exit(1); });
