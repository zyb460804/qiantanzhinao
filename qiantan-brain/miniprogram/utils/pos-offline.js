/**
 * 收银台离线单队列（pendingPosOrders）读写与补传。
 *
 * 这套逻辑原先只写在 pos.js：个人中心统计的是另一条从未写入的旧队列
 * （qt_offline_queue），于是 POS 有离线单时「我的」仍显示「已同步」，
 * 点同步也补不上。抽成独立模块后两个入口共用同一队列、同一补传流程。
 *
 * 逻辑与 wx 解耦：storage/request 可注入，便于 node:test 直接跑。
 */

var KEY = 'pendingPosOrders';
// 队列条数上限：与 offline-sync 的 maxItems=1000 同量级。
// 长期断网连续开单时防止队列无上限增长撑爆 wx 单键 1MB（setStorageSync 抛错且无提示）。
var MAX_ITEMS = 1000;

var wxStorage = {
  get: function (k) { try { return wx.getStorageSync(k); } catch (e) { return []; } },
  set: function (k, v) { try { wx.setStorageSync(k, v); } catch (e) {} },
};

var _inflight = null;

function createStore(storage) {
  var s = storage || wxStorage;
  return {
    read: function () {
      var list = s.get(KEY);
      return Array.isArray(list) ? list : [];
    },
    write: function (list) { s.set(KEY, Array.isArray(list) ? list : []); },
  };
}

/** 历史遗留（无商户归属）条目无法安全发送，标记失败等人工处理 */
function markOrphansFailed(store) {
  var list = store.read();
  var changed = false;
  list.forEach(function (x) {
    if (x.status === 'pending' && !x.merchant_id) {
      x.status = 'failed';
      x.error = '缺少商户归属（旧版本离线单），请切回原商户后重试';
      changed = true;
    }
  });
  if (changed) store.write(list);
  return changed;
}

/**
 * 当前商户的离线单统计。
 * 无归属旧单计入 failed，让用户能看到并处理，而不是永远「已同步」。
 */
function counts(merchantId, storage) {
  var store = createStore(storage);
  var pending = 0, failed = 0;
  store.read().forEach(function (x) {
    if (x.merchant_id && x.merchant_id !== merchantId) return;
    // 无商户归属的旧单补传时一定会被判失败，统计口径提前对齐
    if (x.status === 'pending' && x.merchant_id) pending += 1;
    else if (x.status === 'pending' || x.status === 'failed') failed += 1;
  });
  return { pending: pending, failed: failed };
}

/**
 * 离线单入队（新单插队首），并按 client_id 去重；超过 MAX_ITEMS 时丢弃最旧条目。
 * 收银台断网落单统一走这里，不再裸写 wx.setStorageSync（绕过结构校验/容量约束，
 * 超限抛错会变成无提示的未处理异常）。返回 { dropped, duplicated } 供调用方提示。
 */
function enqueue(order, storage) {
  var store = createStore(storage);
  var list = store.read();
  if (order && typeof order === 'object' && !order.status) {
    order = Object.assign({ status: 'pending', retries: 0 }, order);
  }
  if (order && order.client_id && list.some(function (x) { return x.client_id === order.client_id; })) {
    return { dropped: 0, duplicated: true };
  }
  list.unshift(order);
  var dropped = list.length > MAX_ITEMS ? list.length - MAX_ITEMS : 0;
  if (dropped > 0) list = list.slice(0, MAX_ITEMS);
  store.write(list);
  return { dropped: dropped, duplicated: false };
}

function buildPayload(order) {
  var payload = {
    client_id: order.client_id,
    payment_method: order.payment_method,
    customer_name: order.customer_name || null,
    discount_amount: order.discount_amount,
    items: order.items,
  };
  if (order.payments) payload.payments = order.payments;
  // 熟客集点抵扣：断网前已开的抵扣单补传时必须带上，后端按 client_id 幂等
  // （原单已处理则重放既有订单，不会二次扣点）
  if (order.deduct_points) payload.deduct_points = true;
  return payload;
}

/**
 * 顺序补传当前商户的 pending 单。
 * @param {object} opts
 *   merchantId  当前商户 id
 *   request     必填，(options) => Promise，通常传 app.request
 *   storage     可选，{ get(k), set(k,v) }，默认 wx storage
 *   onSynced    可选，(order) => void
 *   onFailed    可选，(order, err) => void
 * @returns Promise<{synced, failed, pending}>  pending 为补传后仍待传的数量
 */
function sync(opts) {
  opts = opts || {};
  var request = opts.request;
  if (typeof request !== 'function') return Promise.reject(new Error('request required'));
  if (_inflight) return _inflight;

  var store = createStore(opts.storage);
  var mid = opts.merchantId || null;
  markOrphansFailed(store);
  var targets = store.read().filter(function (x) {
    return x.status === 'pending' && x.merchant_id === mid;
  });
  var stats = { synced: 0, failed: 0, pending: 0 };
  if (!targets.length) {
    stats.pending = counts(mid, opts.storage).pending;
    return Promise.resolve(stats);
  }

  var chain = Promise.resolve();
  targets.forEach(function (order) {
    chain = chain.then(function () {
      return request({ url: '/pos/orders', method: 'POST', data: buildPayload(order) })
        .then(function () {
          store.write(store.read().filter(function (x) { return x.client_id !== order.client_id; }));
          stats.synced += 1;
          if (typeof opts.onSynced === 'function') opts.onSynced(order);
        })
        .catch(function (err) {
          // 断网 / 登录态失效不是订单本身的问题：保持 pending，等恢复后再传，
          // 不能标 failed（否则重登后还要人工点重试）。
          var transient = err && (
            err.type === 'network_error' ||
            err.type === 'auth_expired' ||
            err.type === 'staff_auth_expired' ||
            err.type === 'need_login'
          );
          if (transient) {
            var stop = new Error(err.type || 'network_error');
            stop.stop = true;
            throw stop;
          }
          var all = store.read();
          all.forEach(function (x) {
            if (x.client_id === order.client_id) {
              x.status = 'failed';
              x.error = (err && err.body && (err.body.detail || err.body.message)) || '入账失败';
            }
          });
          store.write(all);
          stats.failed += 1;
          if (typeof opts.onFailed === 'function') opts.onFailed(order, err);
        });
    });
  });

  _inflight = chain
    .catch(function (err) {
      if (err && err.stop) return null;
      throw err;
    })
    .then(function () {
      _inflight = null;
      stats.pending = counts(mid, opts.storage).pending;
      return stats;
    }, function (err) {
      _inflight = null;
      throw err;
    });
  return _inflight;
}

/**
 * BUG-026：页面侧「重试/删除失败单」以前裸写 wx.get/setStorageSync，
 * 既绕过了本模块的容量/异常兜底，也未按 merchant_id 过滤（会把其它商户的
 * failed 单一并改成 pending）。以下方法把读写收口到同一 store，
 * 口径与 counts() 一致：无归属旧单归入当前商户处理范围。
 */

/** 当前商户的失败单列表（页面展示用）。 */
function listFailed(merchantId, storage) {
  return createStore(storage).read().filter(function (x) {
    return x.status === 'failed' && (!x.merchant_id || x.merchant_id === merchantId);
  });
}

/** 把当前商户的失败单全部改回 pending，其它商户条目不动。 */
function retryAllFailed(merchantId, storage) {
  var store = createStore(storage);
  var list = store.read();
  list.forEach(function (x) {
    if (x.status === 'failed' && (!x.merchant_id || x.merchant_id === merchantId)) {
      x.status = 'pending';
    }
  });
  store.write(list);
}

/** 单笔失败单改回 pending。 */
function retryOne(clientId, storage) {
  var store = createStore(storage);
  var list = store.read();
  list.forEach(function (x) {
    if (x.client_id === clientId) x.status = 'pending';
  });
  store.write(list);
}

/** 删除单笔离线单。 */
function removeOne(clientId, storage) {
  var store = createStore(storage);
  store.write(store.read().filter(function (x) { return x.client_id !== clientId; }));
}

/** 删除当前商户全部失败单。 */
function removeAllFailed(merchantId, storage) {
  var store = createStore(storage);
  store.write(store.read().filter(function (x) {
    return !(x.status === 'failed' && (!x.merchant_id || x.merchant_id === merchantId));
  }));
}

module.exports = {
  KEY: KEY,
  MAX_ITEMS: MAX_ITEMS,
  counts: counts,
  enqueue: enqueue,
  sync: sync,
  markOrphansFailed: markOrphansFailed,
  listFailed: listFailed,
  retryAllFailed: retryAllFailed,
  retryOne: retryOne,
  removeOne: removeOne,
  removeAllFailed: removeAllFailed,
};
