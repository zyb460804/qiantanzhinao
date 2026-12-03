/**
 * 千摊智脑小程序 —— 本地渲染运行时（用于离线 UI 回归与截图）
 *
 * 设计：在 Node 沙箱里真实执行 app.js / page.js / component.js，
 * 用 wx 桩 + HTTP 录制回放喂数据，拿到页面 onLoad 之后的真实 data，
 * 再交给 wxml.js 渲染成 HTML。目的不是 100% 复刻微信渲染器，
 * 而是让「页面在真实数据下长什么样」可被机器检查与截图。
 */
const fs = require('fs');
const path = require('path');
const http = require('http');
const esm = require('./esm');

const MP = path.resolve(__dirname, '../../../qiantan-brain/miniprogram');

function readFile(p) {
  return fs.readFileSync(p, 'utf8');
}

function deepClone(v) {
  if (v === null || typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(deepClone);
  const out = {};
  for (const k of Object.keys(v)) out[k] = deepClone(v[k]);
  return out;
}

function resolveFile(base) {
  const tries = [base, base + '.js', path.join(base, 'index.js')];
  for (const t of tries) {
    if (fs.existsSync(t) && fs.statSync(t).isFile()) return t;
  }
  return null;
}

/** 极简 CommonJS 加载器：让小程序源码在 Node 下按原样执行。 */
function createLoader(globals) {
  const cache = new Map();
  function load(file) {
    if (cache.has(file)) return cache.get(file).exports;
    const mod = { exports: {} };
    cache.set(file, mod);
    // TDesign 组件 JS 是压缩 ESM，new Function 无法直接执行 import/export。
    // 读文件后先做轻量 ESM→CJS 转译；CommonJS 文件 hasEsm() 为 false，原样返回。
    const code = esm.transpile(readFile(file));
    const dir = path.dirname(file);
    const req = (spec) => {
      // tslib 是 TDesign 压缩产物的编译期依赖，未随 package.json 安装。
      // 直接返回内置 stub，避免 require 失败把整个组件拖挂。
      if (spec === 'tslib') return esm.tslibStub;
      let target;
      if (spec.startsWith('/')) target = path.join(MP, spec);
      else if (spec.startsWith('.')) target = path.resolve(dir, spec);
      else {
        // 裸模块名：能解析就装，纯粹没装的可选依赖给空对象，别让整页渲染挂掉。
        try { return require(spec); } catch (e) {
          if (e && e.code === 'MODULE_NOT_FOUND') return {};
          throw e;
        }
      }
      const real = resolveFile(target);
      if (!real) return {}; // 缺失的相对依赖同样宽松处理，不阻断渲染
      return load(real);
    };
    const fn = new Function(
      'require', 'module', 'exports', 'wx', 'getApp', 'Page', 'Component', 'Behavior',
      'App', 'console', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval',
      'getCurrentPages',
      code
    );
    fn(
      req, mod, mod.exports, globals.wx, globals.getApp, globals.Page, globals.Component,
      globals.Behavior, globals.App, console, setTimeout, clearTimeout, setInterval,
      clearInterval, (...args) => (typeof globals.getCurrentPages === 'function' ? globals.getCurrentPages(...args) : [])
    );
    return mod.exports;
  }
  return load;
}

/* ------------------------------------------------------------------ 网络桩 */

function httpJson(method, url, body, headers) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const payload = body ? Buffer.from(JSON.stringify(body)) : null;
    const req = http.request({
      hostname: u.hostname,
      port: u.port,
      path: u.pathname + u.search,
      method,
      headers: Object.assign(
        { 'Content-Type': 'application/json' },
        payload ? { 'Content-Length': payload.length } : {},
        headers || {}
      ),
      timeout: 15000,
    }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        try { resolve(JSON.parse(text)); } catch (e) { reject(new Error('非 JSON 响应: ' + text.slice(0, 200))); }
      });
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(new Error('timeout')); });
    if (payload) req.write(payload);
    req.end();
  });
}

function makeEmptyFixture(val) {
  if (Array.isArray(val)) return [];
  if (val && typeof val === 'object') {
    const clone = deepClone(val);
    for (const k of Object.keys(clone)) {
      if (Array.isArray(clone[k])) {
        clone[k] = [];
      } else if (typeof clone[k] === 'object' && clone[k] !== null) {
        clone[k] = makeEmptyFixture(clone[k]);
      } else if (k === 'total' || k === 'total_count' || k === 'count') {
        clone[k] = 0;
      } else if (k === 'total_amount' || k === 'total_sales' || k === 'gross_amount' || k === 'profit') {
        clone[k] = 0;
      }
    }
    return clone;
  }
  return val;
}

function createWx(opts) {
  const store = opts.store || {};
  if (opts.apiBase) store.apiBase = opts.apiBase;
  const record = opts.record || null; // { fixtures: {}, mode: 'record'|'replay', state?: 'empty'|'error' }
  const events = opts.events || [];
  const pending = { count: 0 };
  const noop = () => {};

  const wx = {
    __pending: pending,
    __events: events,
    getStorageSync: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? deepClone(store[k]) : ''),
    setStorageSync: (k, v) => { store[k] = deepClone(v); },
    removeStorageSync: (k) => { delete store[k]; },
    clearStorageSync: () => { for (const k of Object.keys(store)) delete store[k]; },
    getAccountInfoSync: () => ({ miniProgram: { envVersion: 'develop', appId: 'wx2e2334a77575f6ca' } }),
    getExtConfigSync: () => ({}),
    getSystemInfoSync: () => ({
      windowWidth: 375, windowHeight: 812, screenWidth: 375, screenHeight: 812,
      pixelRatio: 2, statusBarHeight: 44, safeArea: { top: 44, bottom: 778, left: 0, right: 375, width: 375, height: 734 },
      platform: 'devtools', system: 'iOS 16.0', SDKVersion: '3.5.0', brand: 'devtools', model: 'iPhone X',
    }),
    getWindowInfo: () => ({
      windowWidth: 375, windowHeight: 812, screenWidth: 375, screenHeight: 812,
      pixelRatio: 2, statusBarHeight: 44, safeArea: { top: 44, bottom: 778, left: 0, right: 375, width: 375, height: 734 },
    }),
    getDeviceInfo: () => ({ platform: 'devtools', system: 'iOS 16.0', brand: 'devtools', model: 'iPhone X' }),
    getAppBaseInfo: () => ({ SDKVersion: '3.5.0', theme: 'light', language: 'zh_CN' }),
    getNetworkType: (o) => { o && o.success && o.success({ networkType: 'wifi', isConnected: true }); },
    onNetworkStatusChange: noop,
    offNetworkStatusChange: noop,
    onThemeChange: noop,
    offThemeChange: noop,
    login: (o) => { o && o.success && o.success({ code: 'devtools-code' }); },
    request: (o) => {
      const method = (o.method || 'GET').toUpperCase();
      const url = o.url || '';
      const key = method + ' ' + url.replace(/^https?:\/\/[^/]+/, '') + (o.data && method === 'GET' ? '?' + JSON.stringify(o.data) : (o.data ? ' ' + JSON.stringify(o.data) : ''));
      pending.count += 1;
      const done = (res) => { pending.count -= 1; };
      if (record && record.mode === 'replay') {
        if (record.state === 'error') {
          done();
          setTimeout(() => {
            events.push({ type: 'simulated-error', key });
            o.fail && o.fail({ errMsg: 'request:fail connection timed out' });
            o.complete && o.complete();
          }, 0);
          return;
        }
        let hit = record.fixtures[key];
        // 页面改造后默认日期/筛选会变，旧快照的 query 对不上 → 整页掉进错误态或骨架屏，
        // 走查就看不到真实内容。replay 模式下按「METHOD + path」兜底复用同接口快照，
        // 并记录 fixture-fallback 事件（不静默）。
        if (hit === undefined && record.mode !== 'record') {
          const pathKey = key.split('?')[0];
          const lastSeg = pathKey.split('/').pop() || '';
          const dateSeg = /^(\d{4}-\d{2}(-\d{2})?|\d{8})$/.test(lastSeg);
          const prefix = pathKey.replace(/\/[^/]*$/, '');
          const alt = Object.keys(record.fixtures).find((k) => {
            const kb = k.split('?')[0];
            if (kb === pathKey) return true;
            // 只有「末段是日期」的路径才允许前缀兜底，避免把不同订单/商品的数据混用
            return dateSeg && kb.replace(/\/[^/]*$/, '') === prefix;
          });
          if (alt !== undefined) {
            hit = record.fixtures[alt];
            events.push({ type: 'fixture-fallback', key, from: alt });
          }
        }
        if (record.state === 'empty' && hit !== undefined) {
          hit = makeEmptyFixture(hit);
        }
        done();
        setTimeout(() => {
          if (hit === undefined) {
            events.push({ type: 'fixture-miss', key });
            o.fail && o.fail({ errMsg: 'request:fail fixture miss ' + key });
          } else {
            o.success && o.success({ statusCode: 200, data: deepClone(hit), header: {} });
          }
          o.complete && o.complete();
        }, 0);
        return;
      }
      httpJson(method, url, o.data, o.header).then((body) => {
        if (record && record.mode === 'record') record.fixtures[key] = body;
        done();
        o.success && o.success({ statusCode: 200, data: body, header: {} });
        o.complete && o.complete();
      }).catch((err) => {
        done();
        events.push({ type: 'request-error', key, message: String(err && err.message) });
        o.fail && o.fail({ errMsg: 'request:fail ' + (err && err.message) });
        o.complete && o.complete();
      });
    },
    uploadFile: (o) => { o && o.fail && o.fail({ errMsg: 'uploadFile:fail devtools' }); },
    downloadFile: (o) => { o && o.fail && o.fail({ errMsg: 'downloadFile:fail devtools' }); },
    showToast: (o) => { events.push({ type: 'toast', title: o && o.title }); },
    hideToast: noop,
    showLoading: (o) => { events.push({ type: 'loading', title: o && o.title }); },
    hideLoading: noop,
    showModal: (o) => {
      events.push({ type: 'modal', title: o && o.title, content: o && o.content });
      if (o && o.success) o.success({ confirm: true, cancel: false });
      if (o && o.complete) o.complete();
    },
    showActionSheet: (o) => { events.push({ type: 'actionSheet', items: o && o.itemList }); },
    stopPullDownRefresh: noop,
    startPullDownRefresh: noop,
    setNavigationBarTitle: noop,
    setNavigationBarColor: noop,
    setBackgroundTextStyle: noop,
    setTabBarStyle: noop,
    setTabBarItem: noop,
    navigateTo: (o) => { events.push({ type: 'navigateTo', url: o && o.url }); },
    redirectTo: (o) => { events.push({ type: 'redirectTo', url: o && o.url }); },
    switchTab: (o) => { events.push({ type: 'switchTab', url: o && o.url }); },
    reLaunch: (o) => { events.push({ type: 'reLaunch', url: o && o.url }); },
    navigateBack: noop,
    pageScrollTo: noop,
    nextTick: (fn) => setImmediate(fn),
    setClipboardData: (o) => { o && o.success && o.success({}); },
    vibrateShort: noop,
    vibrateLong: noop,
    createSelectorQuery: () => {
      const q = {
        select: () => q, selectAll: () => q, selectViewport: () => q,
        in: () => q, boundingClientRect: () => q, scrollOffset: () => q,
        fields: () => q, exec: (cb) => { cb && cb([]); }, node: () => q,
      };
      return q;
    },
    createIntersectionObserver: () => ({ relativeTo: function () { return this; }, observe: noop, disconnect: noop }),
    getRecorderManager: () => ({
      start: noop, stop: noop, pause: noop, resume: noop, onStart: noop, onStop: noop,
      onError: noop, onFrameRecorded: noop, onPause: noop, onResume: noop,
    }),
    createInnerAudioContext: () => ({
      play: noop, stop: noop, pause: noop, destroy: noop, seek: noop,
      onEnded: noop, onError: noop, onCanplay: noop, onPlay: noop,
      src: '', autoplay: false, loop: false, volume: 1,
    }),
    getBackgroundAudioManager: () => ({ play: noop, stop: noop, onEnded: noop }),
    getFileSystemManager: () => ({
      readFile: (o) => o && o.fail && o.fail({ errMsg: 'readFile:fail' }),
      writeFile: (o) => o && o.fail && o.fail({ errMsg: 'writeFile:fail' }),
      unlink: (o) => o && o.fail && o.fail({ errMsg: 'unlink:fail' }),
      access: (o) => o && o.fail && o.fail({ errMsg: 'access:fail' }),
      mkdir: (o) => o && o.fail && o.fail({ errMsg: 'mkdir:fail' }),
    }),
    saveFile: (o) => { o && o.fail && o.fail({ errMsg: 'saveFile:fail' }); },
    saveImageToPhotosAlbum: (o) => { o && o.fail && o.fail({ errMsg: 'cancel' }); },
    shareFileMessage: (o) => { o && o.fail && o.fail({ errMsg: 'cancel' }); },
    setClipboardData: (o) => { o && o.success && o.success({}); },
    openSetting: (o) => { o && o.fail && o.fail({ errMsg: 'cancel' }); },
    getSetting: (o) => { o && o.success && o.success({ authSetting: {} }); },
    authorize: (o) => { o && o.fail && o.fail({ errMsg: 'authorize:fail' }); },
    scanCode: (o) => { o && o.fail && o.fail({ errMsg: 'scanCode:fail cancel' }); },
    requestSubscribeMessage: (o) => { o && o.success && o.success({}); },
    requirePlugin: () => ({ getRecordRecognitionManager: () => ({ onStart: noop, onStop: noop, onError: noop, start: noop, stop: noop }) }),
    openBluetoothAdapter: (o) => { o && o.fail && o.fail({ errMsg: 'openBluetoothAdapter:fail' }); },
    closeBluetoothAdapter: noop,
    startBluetoothDevicesDiscovery: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    stopBluetoothDevicesDiscovery: noop,
    onBluetoothDeviceFound: noop,
    offBluetoothDeviceFound: noop,
    createBLEConnection: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    closeBLEConnection: noop,
    getBLEDeviceServices: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    getBLEDeviceCharacteristics: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    onBLECharacteristicValueChange: noop,
    offBLECharacteristicValueChange: noop,
    writeBLECharacteristicValue: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    notifyBLECharacteristicValueChange: (o) => { o && o.fail && o.fail({ errMsg: 'fail' }); },
    setEnableDebug: noop,
    getUpdateManager: () => ({ onCheckForUpdate: noop, onUpdateReady: noop, onUpdateFailed: noop, applyUpdate: noop }),
    onError: noop,
    onUnhandledRejection: noop,
    onPageNotFound: noop,
    onAppShow: noop,
    onAppHide: noop,
    getMenuButtonBoundingClientRect: () => ({ top: 44, height: 32, width: 87, left: 278, right: 365, bottom: 76 }),
  };
  return wx;
}

/* --------------------------------------------------------------- setData */

function setByPath(obj, keyPath, value) {
  const parts = String(keyPath).replace(/\[(\d+)\]/g, '.$1').split('.');
  let cur = obj;
  for (let i = 0; i < parts.length - 1; i += 1) {
    const p = parts[i];
    if (cur[p] === undefined || cur[p] === null) cur[p] = /^\d+$/.test(parts[i + 1]) ? [] : {};
    cur = cur[p];
  }
  cur[parts[parts.length - 1]] = value;
}

/* ------------------------------------------------------------- 组件/页面 */

function mergeBehavior(target, behavior) {
  if (!behavior) return;
  if (Array.isArray(behavior)) { behavior.forEach((b) => mergeBehavior(target, b)); return; }
  if (behavior.methods) Object.assign(target, behavior.methods);
  if (behavior.data) target.data = Object.assign({}, behavior.data, target.data);
}

function createRenderContext(opts) {
  const ctx = {
    MP,
    wx: createWx(opts),
    store: opts.store || {},
    events: opts.events || [],
    record: opts.record || null,
    app: null,
    errors: [],
    components: new Map(),
    pageConfigs: new Map(),
  };
  ctx.getCurrentPages = () => [];
  ctx.Behavior = (def) => def;
  ctx.App = (def) => { ctx.appDef = def; };
  ctx.Page = (def) => { ctx.lastPageDef = def; };
  ctx.Component = (def) => { ctx.lastComponentDef = def; };
  ctx.getApp = () => ctx.app;
  ctx.loader = createLoader(ctx);

  // 载入 app.js
  try {
    ctx.loader(path.join(MP, 'app.js'));
  } catch (e) {
    ctx.errors.push({ scope: 'app.js', message: String(e && e.stack || e) });
  }
  if (ctx.appDef) {
    const app = Object.assign({}, ctx.appDef);
    app.globalData = deepClone(ctx.appDef.globalData || {});
    for (const k of Object.keys(app)) {
      if (typeof app[k] === 'function') app[k] = app[k].bind(app);
    }
    ctx.app = app;
    ctx.app.globalData.apiBase = opts.apiBase;
    ctx.app.globalData.apiConfigured = true;
    ctx.app.globalData.accessToken = opts.token || '';
    try { ctx.app.onLaunch && ctx.app.onLaunch({}); } catch (e) {
      ctx.errors.push({ scope: 'app.onLaunch', message: String(e && e.stack || e) });
    }
  }
  return ctx;
}

function instantiatePage(ctx, route) {
  const file = path.join(MP, route + '.js');
  ctx.lastPageDef = null;
  try {
    ctx.loader(file);
  } catch (e) {
    ctx.errors.push({ scope: route, message: String(e && e.stack || e) });
    return null;
  }
  const def = ctx.lastPageDef;
  if (!def) {
    ctx.errors.push({ scope: route, message: 'Page() 未被调用' });
    return null;
  }
  const page = Object.assign({}, def);
  page.data = deepClone(def.data || {});
  page.route = route;
  page.__setDataCount = 0;
  page.__setDataBytes = 0;
  page.setData = function (patch, cb) {
    if (!patch) return;
    let bytes = 0;
    for (const k of Object.keys(patch)) {
      if (patch[k] !== undefined) bytes += JSON.stringify(patch[k] === undefined ? null : patch[k]).length;
      setByPath(page.data, k, patch[k]);
    }
    page.__setDataCount += 1;
    page.__setDataBytes += bytes;
    if (typeof cb === 'function') setImmediate(cb);
  };
  (def.behaviors || []).forEach((b) => mergeBehavior(page, b));
  page.__def = def;
  return page;
}

function loadComponentDef(ctx, absPath) {
  if (ctx.components.has(absPath)) return ctx.components.get(absPath);
  ctx.lastComponentDef = null;
  try {
    ctx.loader(absPath + '.js');
  } catch (e) {
    ctx.errors.push({ scope: absPath, message: String(e && e.stack || e) });
    return null;
  }
  const def = ctx.lastComponentDef;
  ctx.components.set(absPath, def);
  return def;
}

/* --------------------------------------------------------------- 生命周期 */

async function settle(ctx, rounds = 6) {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise((r) => setTimeout(r, 12));
    if (ctx.wx.__pending.count === 0) {
      // 再等一拍，让 then 链把 setData 落完
      await new Promise((r) => setTimeout(r, 12));
      if (ctx.wx.__pending.count === 0) break;
    }
  }
}

async function runPage(ctx, route, query) {
  const page = instantiatePage(ctx, route);
  if (!page) return null;
  ctx.getCurrentPages = () => [page];
  const call = async (name) => {
    if (typeof page[name] !== 'function') return;
    try {
      const r = page[name](query || {});
      if (r && typeof r.then === 'function') await r;
    } catch (e) {
      ctx.errors.push({ scope: route + '.' + name, message: String(e && e.stack || e) });
    }
    await settle(ctx, 3);
  };
  await call('onLoad');
  await call('onShow');
  await settle(ctx);
  return page;
}

module.exports = {
  MP, deepClone, createRenderContext, runPage, instantiatePage,
  loadComponentDef, resolveFile, readFile,
};
