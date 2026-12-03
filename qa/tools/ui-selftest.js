/**
 * v6 交互层运行时自测
 *   node qa/tools/ui-selftest.js
 * 验证两件事：
 *   1) utils/ui.js 在没有宿主时确实走 wx 原生降级，且返回值语义正确（confirm→boolean、prompt→string|null）
 *   2) components/ui-host 的 _open/_finish 不会让 Promise 悬挂，取消/确认都能决议
 */
'use strict';

const path = require('path');
const assert = require('assert');

const MP = path.resolve(__dirname, '../../qiantan-brain/miniprogram');
let failures = 0;
function check(name, fn) {
  try {
    fn();
    console.log('  PASS  ' + name);
  } catch (e) {
    failures += 1;
    console.log('  FAIL  ' + name + '  ->  ' + (e && e.message));
  }
}
async function checkAsync(name, fn) {
  try {
    await fn();
    console.log('  PASS  ' + name);
  } catch (e) {
    failures += 1;
    console.log('  FAIL  ' + name + '  ->  ' + (e && e.message));
  }
}

/* ----------------------------- 1. utils/ui.js ----------------------------- */

const calls = [];
global.wx = {
  showModal(o) {
    calls.push({ api: 'showModal', o });
    const r = o.__answer || { confirm: false };
    // 用真实异步语义：success 在下一拍回调
    setTimeout(() => { o.success && o.success(r); o.complete && o.complete(); }, 0);
  },
  showActionSheet(o) {
    calls.push({ api: 'showActionSheet', o });
    setTimeout(() => { o.success && o.success({ tapIndex: 1 }); o.complete && o.complete(); }, 0);
  },
  showToast(o) { calls.push({ api: 'showToast', o }); },
  showLoading(o) { calls.push({ api: 'showLoading', o }); },
  hideLoading() { calls.push({ api: 'hideLoading', o: {} }); }
};
global.getCurrentPages = () => [];

const ui = require(path.join(MP, 'utils/ui.js'));

(async () => {
  console.log('utils/ui.js 降级路径');
  await checkAsync('confirm 点确定 -> true', async () => {
    calls.length = 0;
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { calls.push({ api: 'showModal', o }); setTimeout(() => { o.success({ confirm: true }); o.complete(); }, 0); };
    const r = await ui.confirm({ title: 't', content: 'c' });
    global.wx.showModal = original;
    assert.strictEqual(r, true);
    assert.strictEqual(calls[0].api, 'showModal');
  });

  await checkAsync('confirm 点取消 -> false', async () => {
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { setTimeout(() => { o.success({ confirm: false, cancel: true }); o.complete(); }, 0); };
    const r = await ui.confirm({ title: 't' });
    global.wx.showModal = original;
    assert.strictEqual(r, false);
  });

  await checkAsync('danger 带 consequence 且按钮标红', async () => {
    let captured = null;
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { captured = o; setTimeout(() => { o.success({ confirm: true }); o.complete(); }, 0); };
    const r = await ui.danger({ title: '删', content: '删除这条', consequence: '对账会少一笔' });
    global.wx.showModal = original;
    assert.strictEqual(r, true);
    assert.ok(captured.content.includes('对账会少一笔'), 'consequence 未拼进 content');
    assert.strictEqual(captured.confirmColor, '#d93a2b');
  });

  await checkAsync('prompt 返回输入内容', async () => {
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { setTimeout(() => { o.success({ confirm: true, content: '12.5' }); o.complete(); }, 0); };
    const r = await ui.prompt({ title: '金额', value: '10' });
    global.wx.showModal = original;
    assert.strictEqual(r, '12.5');
  });

  await checkAsync('prompt 取消 -> null（不是 false / 空串）', async () => {
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { setTimeout(() => { o.success({ confirm: false, cancel: true }); o.complete(); }, 0); };
    const r = await ui.prompt({ title: '金额' });
    global.wx.showModal = original;
    assert.strictEqual(r, null);
  });

  await checkAsync('choose 返回 index/label/value', async () => {
    const r = await ui.choose({ items: [{ label: '现金', value: 'cash' }, { label: '微信', value: 'wx' }] });
    assert.strictEqual(r.index, 1);
    assert.strictEqual(r.value, 'wx');
  });

  await checkAsync('alert 不弹取消按钮', async () => {
    let captured = null;
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { captured = o; setTimeout(() => { o.success({ confirm: true }); o.complete(); }, 0); };
    await ui.alert({ content: '知道了' });
    global.wx.showModal = original;
    assert.strictEqual(captured.showCancel, false);
  });

  await checkAsync('无宿主时 pickDate 安全返回 null（不抛错）', async () => {
    const r = await ui.pickDate({});
    assert.strictEqual(r, null);
  });

  /* ------------------------- 2. 有宿主时是否转发 ------------------------- */
  console.log('utils/ui.js 宿主转发');
  await checkAsync('存在 #ui-host 时优先走组件，不碰 wx.showModal', async () => {
    const seen = [];
    const fakeHost = {
      confirm(o) { seen.push(o); return Promise.resolve(true); },
      danger(o) { seen.push(o); return Promise.resolve(false); }
    };
    global.getCurrentPages = () => [{ selectComponent: (sel) => (sel === '#ui-host' ? fakeHost : null) }];
    const before = calls.length;
    const r = await ui.confirm({ title: '走宿主' });
    const r2 = await ui.danger({ title: '走宿主', consequence: 'x' });
    global.getCurrentPages = () => [];
    assert.strictEqual(r, true);
    assert.strictEqual(r2, false);
    assert.strictEqual(seen.length, 2);
    const modalCalls = calls.slice(before).filter((c) => c.api === 'showModal');
    assert.strictEqual(modalCalls.length, 0, '不应回落到 wx.showModal');
  });

  await checkAsync('宿主方法抛错时回落原生，不炸页面', async () => {
    const fakeHost = { confirm() { throw new Error('boom'); } };
    global.getCurrentPages = () => [{ selectComponent: () => fakeHost }];
    const original = global.wx.showModal;
    global.wx.showModal = (o) => { setTimeout(() => { o.success({ confirm: true }); o.complete(); }, 0); };
    const r = await ui.confirm({ title: 'x' });
    global.wx.showModal = original;
    global.getCurrentPages = () => [];
    assert.strictEqual(r, true);
  });

  /* ---------------------------- 3. ui-host ---------------------------- */
  console.log('components/ui-host 决议语义');
  let def = null;
  global.Component = (d) => { def = d; };
  global.getApp = () => ({ globalData: { theme: 'dark', elderMode: true, reduceMotion: false } });
  require(path.join(MP, 'components/ui-host/ui-host.js'));
  assert.ok(def && def.methods, 'ui-host 未注册 Component');

  function makeInstance() {
    const inst = { data: JSON.parse(JSON.stringify(def.data)) };
    Object.assign(inst, def.methods);
    inst.setData = function (patch) {
      Object.keys(patch).forEach((k) => {
        if (k.indexOf('.') > 0) {
          const [a, b] = k.split('.');
          inst.data[a] = Object.assign({}, inst.data[a], { [b]: patch[k] });
        } else {
          inst.data[k] = patch[k];
        }
      });
    };
    return inst;
  }

  await checkAsync('confirm 确认 -> resolve(true) 且弹层关闭', async () => {
    const inst = makeInstance();
    const p = inst.confirm({ title: 'x' });
    assert.strictEqual(inst.data.dialog.show, true);
    inst.onDialogConfirm();
    assert.strictEqual(await p, true);
    assert.strictEqual(inst.data.dialog.show, false);
  });

  await checkAsync('confirm 取消 -> resolve(false)', async () => {
    const inst = makeInstance();
    const p = inst.confirm({ title: 'x' });
    inst.onDialogCancel();
    assert.strictEqual(await p, false);
  });

  await checkAsync('prompt 输入后确认 -> resolve(字符串)', async () => {
    const inst = makeInstance();
    const p = inst.prompt({ title: '金额', value: '10' });
    inst.onDialogInput({ detail: { value: '23.5' } });
    inst.onDialogConfirm();
    assert.strictEqual(await p, '23.5');
  });

  await checkAsync('prompt 取消 -> resolve(null)', async () => {
    const inst = makeInstance();
    const p = inst.prompt({ title: '金额' });
    inst.onDialogCancel();
    assert.strictEqual(await p, null);
  });

  await checkAsync('danger 使用危险主按钮主题', async () => {
    const inst = makeInstance();
    const p = inst.danger({ title: '删', content: 'x', consequence: '后果' });
    assert.strictEqual(inst.data.dialog.confirmBtn.theme, 'danger');
    assert.ok(inst.data.dialog.content.includes('后果'));
    inst.onDialogConfirm();
    await p;
  });

  await checkAsync('choose 选中项 -> resolve({index,label,value})', async () => {
    const inst = makeInstance();
    const p = inst.choose({ items: [{ label: 'A', value: 'a' }, { label: 'B', value: 'b' }] });
    inst.onListTap({ currentTarget: { dataset: { i: 1 } } });
    const r = await p;
    assert.strictEqual(r.value, 'b');
    assert.strictEqual(r.index, 1);
  });

  await checkAsync('连续打开两次不会让第一个 Promise 悬挂', async () => {
    const inst = makeInstance();
    const p1 = inst.confirm({ title: 'first' });
    const p2 = inst.confirm({ title: 'second' });
    assert.strictEqual(await p1, null, '被顶替的 Promise 应以 null 结束');
    inst.onDialogConfirm();
    assert.strictEqual(await p2, true);
  });

  await checkAsync('pickDate 快捷项直接给出日期字符串', async () => {
    const inst = makeInstance();
    const p = inst.pickDate({});
    const items = inst.data.list.items;
    assert.ok(items.length >= 4, '快捷项不足');
    assert.ok(/^\d{4}-\d{2}-\d{2}$/.test(items[0].value), '今天不是 YYYY-MM-DD：' + items[0].value);
    inst.onListTap({ currentTarget: { dataset: { i: 0 } } });
    const r = await p;
    assert.ok(/^\d{4}-\d{2}-\d{2}$/.test(r), '返回值不是日期：' + r);
  });

  await checkAsync('主题同步读取 globalData（深色/大字）', async () => {
    const inst = makeInstance();
    inst._syncTheme();
    assert.strictEqual(inst.data.uiDark, true);
    assert.strictEqual(inst.data.elderMode, true);
  });

  await checkAsync('pickDate quick=false 配置 YYYY-MM-DD 格式且裁剪时间后缀', async () => {
    const inst = makeInstance();
    const p = inst.pickDate({ value: '2026-11-19', quick: false });
    assert.strictEqual(inst.data.date.show, true);
    assert.strictEqual(inst.data.date.mode, 'date');
    assert.strictEqual(inst.data.date.format, 'YYYY-MM-DD');
    inst.onDateConfirm({ detail: { value: '2026-11-19 00:00:00' } });
    assert.strictEqual(await p, '2026-11-19');
  });

  await checkAsync('pickDate mode=month 配置 YYYY-MM 格式', async () => {
    const inst = makeInstance();
    const p = inst.pickDate({ value: '2026-11-01', mode: 'month', quick: false });
    assert.strictEqual(inst.data.date.mode, 'month');
    assert.strictEqual(inst.data.date.format, 'YYYY-MM');
    inst.onDateConfirm({ detail: { value: '2026-10-01' } });
    assert.strictEqual(await p, '2026-10');
  });

  await checkAsync('连续两次 prompt 不残留上次输入缓冲', async () => {
    const inst = makeInstance();
    const p1 = inst.prompt({ title: 'first', value: '10' });
    inst.onDialogInput({ detail: { value: '999' } });
    const p2 = inst.prompt({ title: 'second', value: '50' });
    assert.strictEqual(await p1, null);
    inst.onDialogConfirm();
    assert.strictEqual(await p2, '50');
  });

  console.log('');
  if (failures) {
    console.log('结果：' + failures + ' 项失败');
    process.exit(1);
  }
  console.log('结果：全部通过');
})();
