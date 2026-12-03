/**
 * 离线记账 / 断网同步 —— 客户端持久化队列与同步引擎。
 *
 * 设计目标：
 *   1. 核心逻辑不依赖 wx / app 实例，可通过依赖注入在 Node 测试。
 *   2. wx 环境使用 createWxQueueSync() 工厂一行接入。
 *   3. 幂等键由客户端生成，服务端按 idempotency_key 唯一约束去重。
 *
 * 使用方式（pos.js）：
 *   var offlineSync = require('../../utils/offline-sync');
 *   var queue = offlineSync.getQueue();           // 单例
 *   queue.enqueue({ idempotency_key, event_type:'sale', ... });
 *   queue.sync();                                 // 有网则立即同步
 */

var STORAGE_KEY = 'qt_offline_queue';
var MAX_RETRIES = 5;

function uuidv4() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
    var r = (Math.random() * 16) | 0;
    var v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function clone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

/**
 * 内存存储适配器（用于单测与无状态回退）
 */
function MemoryStorage(initData) {
  this._data = initData ? JSON.parse(JSON.stringify(initData)) : {};
}
MemoryStorage.prototype.get = function (k) { return this._data[k]; };
MemoryStorage.prototype.set = function (k, v) { this._data[k] = v; };
MemoryStorage.prototype.remove = function (k) { delete this._data[k]; };

/**
 * 同步存储适配器（包装 wx.getStorageSync / wx.setStorageSync）
 */
function SyncStorage(wxStorage) {
  this._storage = wxStorage || (typeof wx !== 'undefined' ? {
    get: function (k) { return wx.getStorageSync(k); },
    set: function (k, v) { wx.setStorageSync(k, v); }
  } : new MemoryStorage());
}
SyncStorage.prototype.get = function (k) { return this._storage.get(k); };
SyncStorage.prototype.set = function (k, v) { this._storage.set(k, v); };

/**
 * 结构化持久化存储适配器（模拟 IndexedDB 分片、命名空间隔离与事务快照）
 */
function IndexedDbLikeStorage(options) {
  options = options || {};
  this.namespace = options.namespace || 'qt_idb';
  this.backend = options.backend || new MemoryStorage();
  this._cache = {};
}
IndexedDbLikeStorage.prototype._key = function (key) {
  return this.namespace + ':' + key;
};
IndexedDbLikeStorage.prototype.get = function (key) {
  var fullKey = this._key(key);
  if (this._cache[fullKey] !== undefined) return this._cache[fullKey];
  var raw = this.backend.get(fullKey);
  if (raw !== undefined && raw !== null) {
    if (typeof raw === 'string') {
      try { this._cache[fullKey] = JSON.parse(raw); } catch (e) { this._cache[fullKey] = raw; }
    } else {
      this._cache[fullKey] = raw;
    }
  }
  return this._cache[fullKey];
};
IndexedDbLikeStorage.prototype.set = function (key, value) {
  var fullKey = this._key(key);
  this._cache[fullKey] = value;
  var serialized = typeof value === 'object' ? JSON.stringify(value) : value;
  this.backend.set(fullKey, serialized);
};
IndexedDbLikeStorage.prototype.remove = function (key) {
  var fullKey = this._key(key);
  delete this._cache[fullKey];
  if (typeof this.backend.remove === 'function') {
    this.backend.remove(fullKey);
  } else {
    this.backend.set(fullKey, null);
  }
};

function _parseDocTs(raw) {
  if (raw === null || raw === undefined || raw === '') return 0;
  if (typeof raw === 'number') return isFinite(raw) ? raw : 0;
  var s = String(raw).trim();
  if (!s) return 0;
  if (/^\d+$/.test(s)) return Number(s) || 0;
  var norm = s.replace(/^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})/, '$1T$2');
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(norm)) norm += 'Z';
  var ts = new Date(norm).getTime();
  if (isNaN(ts)) ts = new Date(s.replace(/-/g, '/')).getTime();
  return isNaN(ts) ? 0 : ts;
}

/**
 * 双向同步冲突合并器 (Conflict Resolver)
 */
var ConflictResolver = {
  STRATEGY: {
    LWW: 'LWW',                     // 最后写入者胜 (Last-Write-Wins)
    FIELD_MERGE: 'FIELD_MERGE',     // 字段级智能合并
    DELTA_MERGE: 'DELTA_MERGE'      // 数值增量合并
  },

  resolve: function (localDoc, remoteDoc, strategy, options) {
    strategy = strategy || ConflictResolver.STRATEGY.LWW;
    options = options || {};
    var fieldRules = options.fieldRules || {};

    if (!localDoc && !remoteDoc) return { resolved: null, hasConflict: false };
    if (!localDoc) return { resolved: clone(remoteDoc), hasConflict: false, winner: 'remote' };
    if (!remoteDoc) return { resolved: clone(localDoc), hasConflict: false, winner: 'local' };

    // 1. LWW (Last-Write-Wins)
    if (strategy === ConflictResolver.STRATEGY.LWW) {
      var localTs = _parseDocTs(localDoc.updated_at || localDoc.event_time || localDoc.created_at);
      var remoteTs = _parseDocTs(remoteDoc.updated_at || remoteDoc.event_time || remoteDoc.created_at);
      var winner = (localTs >= remoteTs) ? 'local' : 'remote';
      var resolved = winner === 'local' ? clone(localDoc) : clone(remoteDoc);
      return {
        strategy: 'LWW',
        winner: winner,
        resolved: resolved,
        hasConflict: localTs !== remoteTs,
        diffFields: ConflictResolver._diffFields(localDoc, remoteDoc)
      };
    }

    // 2. FIELD_MERGE (字段级合并)
    if (strategy === ConflictResolver.STRATEGY.FIELD_MERGE) {
      var merged = clone(remoteDoc);
      var conflicts = [];
      var keys = {};
      for (var k1 in localDoc) if (Object.prototype.hasOwnProperty.call(localDoc, k1)) keys[k1] = true;
      for (var k2 in remoteDoc) if (Object.prototype.hasOwnProperty.call(remoteDoc, k2)) keys[k2] = true;

      for (var key in keys) {
        var lVal = localDoc[key];
        var rVal = remoteDoc[key];
        if (lVal === rVal) {
          merged[key] = lVal;
          continue;
        }

        var rule = fieldRules[key] || 'LWW';
        if (rule === 'prefer_local') {
          merged[key] = lVal;
        } else if (rule === 'prefer_remote') {
          merged[key] = rVal;
        } else if (rule === 'numeric_delta') {
          var baseVal = Number(fieldRules._baseSnapshot && fieldRules._baseSnapshot[key]) || 0;
          var delta = Number(lVal || 0) - baseVal;
          merged[key] = Number(rVal || 0) + delta;
        } else if (rule === 'status_forward_only') {
          var order = ['draft', 'pending', 'confirmed', 'paid', 'completed', 'closed', 'cancelled'];
          var li = order.indexOf(lVal);
          var ri = order.indexOf(rVal);
          merged[key] = (li >= ri) ? lVal : rVal;
        } else if (rule === 'notes_concat') {
          merged[key] = (rVal ? rVal + ' | ' : '') + (lVal || '');
        } else {
          var lTs = _parseDocTs(localDoc.updated_at || localDoc.event_time || localDoc.created_at);
          var rTs = _parseDocTs(remoteDoc.updated_at || remoteDoc.event_time || remoteDoc.created_at);
          merged[key] = (lTs >= rTs) ? lVal : rVal;
        }

        conflicts.push({
          field: key,
          local: lVal,
          remote: rVal,
          resolved: merged[key],
          rule: rule
        });
      }

      return {
        strategy: 'FIELD_MERGE',
        resolved: merged,
        conflicts: conflicts,
        hasConflict: conflicts.length > 0
      };
    }

    // 3. DELTA_MERGE
    if (strategy === ConflictResolver.STRATEGY.DELTA_MERGE) {
      var deltaDoc = clone(remoteDoc);
      var deltaConflicts = [];
      for (var dKey in localDoc) {
        if (!Object.prototype.hasOwnProperty.call(localDoc, dKey)) continue;
        if (typeof localDoc[dKey] === 'number') {
          var dL = Number(localDoc[dKey] || 0);
          var dR = Number(remoteDoc[dKey] || 0);
          deltaDoc[dKey] = dR + dL;
          deltaConflicts.push({ field: dKey, local: dL, remote: dR, resolved: deltaDoc[dKey], rule: 'sum' });
        } else {
          deltaDoc[dKey] = localDoc[dKey] !== undefined ? localDoc[dKey] : remoteDoc[dKey];
        }
      }
      return {
        strategy: 'DELTA_MERGE',
        resolved: deltaDoc,
        conflicts: deltaConflicts,
        hasConflict: deltaConflicts.length > 0
      };
    }

    return { resolved: clone(remoteDoc), hasConflict: false };
  },

  _diffFields: function (a, b) {
    var diffs = [];
    var all = {};
    for (var k in a) if (Object.prototype.hasOwnProperty.call(a, k)) all[k] = true;
    for (var j in b) if (Object.prototype.hasOwnProperty.call(b, j)) all[j] = true;
    for (var f in all) {
      if (a[f] !== b[f]) diffs.push(f);
    }
    return diffs;
  },

  resolveBatch: function (localDocs, remoteDocs, strategy, options) {
    options = options || {};
    var idField = options.idField || 'idempotency_key';
    var localMap = {};
    (localDocs || []).forEach(function (d) {
      if (d && d[idField]) localMap[d[idField]] = d;
    });

    var remoteMap = {};
    (remoteDocs || []).forEach(function (d) {
      if (d && d[idField]) remoteMap[d[idField]] = d;
    });

    var mergedList = [];
    var conflictLogs = [];
    var seenIds = {};

    for (var id in localMap) {
      seenIds[id] = true;
      var loc = localMap[id];
      var rem = remoteMap[id];
      if (rem) {
        var result = ConflictResolver.resolve(loc, rem, strategy, options);
        mergedList.push(result.resolved);
        if (result.hasConflict) {
          conflictLogs.push({
            id: id,
            strategy: result.strategy,
            conflicts: result.conflicts || result.diffFields,
            resolved_at: Date.now()
          });
        }
      } else {
        mergedList.push(clone(loc));
      }
    }

    for (var remId in remoteMap) {
      if (!seenIds[remId]) {
        mergedList.push(clone(remoteMap[remId]));
      }
    }

    return {
      merged: mergedList,
      conflicts: conflictLogs
    };
  }
};

/**
 * 持久化队列核心。
 * 只负责本地队列的读写、状态流转，不直接发网络请求。
 */
function OfflineQueueCore(options) {
  this.storage = options.storage;          // { get(key), set(key, val) }
  this.key = options.key || STORAGE_KEY;
  this.maxItems = options.maxItems || 1000;
  this.ttlDays = options.ttlDays || 7;
}

OfflineQueueCore.prototype._read = function () {
  var raw = this.storage.get(this.key);
  if (!raw) return [];
  if (Array.isArray(raw)) return raw;
  try { return JSON.parse(raw); } catch (e) { return []; }
};

OfflineQueueCore.prototype._write = function (items) {
  this.storage.set(this.key, items);
};

OfflineQueueCore.prototype.enqueue = function (item) {
  if (!item || !item.idempotency_key) {
    throw new Error('enqueue requires item.idempotency_key');
  }
  var items = this._read();
  if (items.length >= this.maxItems) {
    throw new Error('OfflineQueueFull: max ' + this.maxItems + ' items');
  }
  items.unshift({
    idempotency_key: item.idempotency_key,
    // H-M02（QA 2026-10-10）：条目必须归属商户 —— 换商户登录后同步引擎只发
    // 当前商户的条目，杜绝「A 摊离线账写进 B 摊账本」。历史版本无此字段，
    // SyncEngine 会把无归属的 pending 条目标记为 failed（不发送）。
    merchant_id: item.merchant_id || null,
    event_type: item.event_type || 'sale',
    product_id: item.product_id || null,
    product_name: item.product_name || null,
    quantity: item.quantity,
    unit: item.unit || '斤',
    unit_cost: item.unit_cost,
    unit_price: item.unit_price,
    total_amount: item.total_amount,
    event_time: item.event_time || new Date().toISOString(),
    notes: item.notes || '',
    source: item.source || 'offline',
    status: 'pending',
    retry_count: 0,
    created_at: Date.now(),
  });
  this._write(items);
  return items[0];
};

OfflineQueueCore.prototype.markSyncing = function (idempotency_key) {
  var items = this._read();
  var found = false;
  for (var i = 0; i < items.length; i++) {
    if (items[i].idempotency_key === idempotency_key) {
      items[i].status = 'syncing';
      found = true;
      break;
    }
  }
  if (found) this._write(items);
  return found;
};

OfflineQueueCore.prototype.markSynced = function (idempotency_key) {
  var items = this._read();
  var next = items.filter(function (it) { return it.idempotency_key !== idempotency_key; });
  this._write(next);
  return items.length !== next.length;
};

OfflineQueueCore.prototype.markFailed = function (idempotency_key, errType) {
  var items = this._read();
  var found = false;
  for (var i = 0; i < items.length; i++) {
    if (items[i].idempotency_key === idempotency_key) {
      items[i].status = 'pending';
      items[i].retry_count = (items[i].retry_count || 0) + 1;
      items[i].last_error = errType || 'unknown';
      found = true;
      break;
    }
  }
  if (found) this._write(items);
  return found;
};

OfflineQueueCore.prototype.markExhausted = function (idempotency_key, errType) {
  var items = this._read();
  var found = false;
  for (var i = 0; i < items.length; i++) {
    if (items[i].idempotency_key === idempotency_key) {
      items[i].status = 'failed';
      items[i].last_error = errType || 'max_retries';
      found = true;
      break;
    }
  }
  if (found) this._write(items);
  return found;
};

OfflineQueueCore.prototype.retryFailed = function (idempotency_key) {
  var items = this._read();
  var found = false;
  for (var i = 0; i < items.length; i++) {
    if (items[i].idempotency_key === idempotency_key && items[i].status === 'failed') {
      items[i].status = 'pending';
      items[i].retry_count = 0;
      items[i].last_error = null;
      found = true;
      break;
    }
  }
  if (found) this._write(items);
  return found;
};

OfflineQueueCore.prototype.counts = function () {
  var counts = { pending: 0, syncing: 0, failed: 0, total: 0 };
  this._read().forEach(function (item) {
    counts.total += 1;
    if (Object.prototype.hasOwnProperty.call(counts, item.status)) counts[item.status] += 1;
  });
  return counts;
};

OfflineQueueCore.prototype.prune = function () {
  var cutoff = Date.now() - this.ttlDays * 24 * 60 * 60 * 1000;
  var items = this._read().filter(function (it) {
    return (it.created_at || 0) > cutoff;
  });
  this._write(items);
  return items.length;
};

/**
 * 把卡在 'syncing' 的孤儿条目复位为 pending。
 * markSyncing 之后请求在途时进程被杀，条目会永久停留 syncing——_run 只拾取
 * pending（见下），没有这条恢复逻辑就不会重放。同步引擎单飞（start 的 isRunning
 * 守卫），_run 开始时存在的 syncing 一定是上次中断残留；服务端按 idempotency_key
 * 唯一约束去重，重放安全。
 */
OfflineQueueCore.prototype.recoverSyncing = function () {
  var items = this._read();
  var changed = false;
  for (var i = 0; i < items.length; i++) {
    if (items[i] && items[i].status === 'syncing') {
      items[i].status = 'pending';
      changed = true;
    }
  }
  if (changed) this._write(items);
  return changed;
};

OfflineQueueCore.prototype.setCheckpoint = function (cursor) {
  this.storage.set(this.key + '_checkpoint', cursor);
};

OfflineQueueCore.prototype.getCheckpoint = function () {
  return this.storage.get(this.key + '_checkpoint') || null;
};

OfflineQueueCore.prototype.clearCheckpoint = function () {
  this.storage.set(this.key + '_checkpoint', null);
};

OfflineQueueCore.prototype.recordConflict = function (conflictLog) {
  var logKey = this.key + '_conflicts';
  var raw = this.storage.get(logKey);
  var logs = [];
  if (raw) {
    try { logs = Array.isArray(raw) ? raw : JSON.parse(raw); } catch (e) { logs = []; }
  }
  logs.unshift(conflictLog);
  if (logs.length > 500) logs = logs.slice(0, 500);
  this.storage.set(logKey, logs);
};

OfflineQueueCore.prototype.getConflictLogs = function () {
  var logKey = this.key + '_conflicts';
  var raw = this.storage.get(logKey);
  if (!raw) return [];
  if (Array.isArray(raw)) return raw;
  try { return JSON.parse(raw); } catch (e) { return []; }
};

OfflineQueueCore.prototype.clearConflictLogs = function () {
  this.storage.set(this.key + '_conflicts', []);
};

/**
 * 同步引擎。
 * 轮询 pending 项，支持 FIFO 单条/分片批次提交、断点续传、双向冲突合并与指数退避重试。
 */
function SyncEngine(options) {
  this.queue = options.queue;
  this.transmitter = options.transmitter; // function(item) -> Promise
  // H-M02：注入「当前商户 ID」读取器（wx 环境默认取 app.getMerchantId()，
  // Node 测试可注入假实现）。为空/不匹配的条目一律不发。
  this.getCurrentMerchantId = options.getCurrentMerchantId || null;
  this.isRunning = false;
  this.maxRetries = options.maxRetries || MAX_RETRIES;
  this.baseDelayMs = options.baseDelayMs || 2000;
  this.onResult = options.onResult || null;

  // 强化：批处理分片与双向增量同步
  this.batchSize = options.batchSize || 1;
  this.batchTransmitter = options.batchTransmitter || null;
  this.puller = options.puller || null;
  this.conflictResolver = options.conflictResolver || ConflictResolver;
  this.lastPulledAt = options.lastPulledAt || 0;
}

function isTransientSyncError(err, errType) {
  if (
    errType === 'network_error' ||
    errType === 'server_error' ||
    errType === 'auth_expired' ||
    errType === 'staff_auth_expired' ||
    errType === 'need_login' ||
    errType === 'rate_limited'
  ) {
    return true;
  }
  var code = err && err.statusCode;
  return code === 401 || code === 408 || code === 429 || (typeof code === 'number' && code >= 500);
}

SyncEngine.prototype._backoffMs = function (retryCount) {
  return Math.min(this.baseDelayMs * Math.pow(2, retryCount), 32000);
};

SyncEngine.prototype._sleep = function (ms) {
  // 复核：一次性延时 / 已有句柄由 onHide、onUnload 清理，无需额外注销。
  return new Promise(function (resolve) { setTimeout(resolve, ms); });
};

SyncEngine.prototype.start = async function () {
  if (this.isRunning) return;
  this.isRunning = true;
  try {
    await this._run();
  } finally {
    this.isRunning = false;
  }
};

SyncEngine.prototype._run = async function () {
  var self = this;
  var currentMid = this.getCurrentMerchantId ? this.getCurrentMerchantId() : null;
  // 上次中断遗留的 syncing 孤儿条目先复位为 pending（幂等键去重，重放安全）；
  // 顺带执行 7 天 TTL 清理，避免过期条目永久滞留。
  this.queue.recoverSyncing();
  this.queue.prune();
  // H-M02（QA 2026-10-10）：历史遗留的无 merchant_id 条目无法安全归属，
  // 标记为 failed（不发送、不丢数据，可在「我的-离线队列」看到），防止
  // 以当前登录商户的 token 把他人离线账写入服务端。
  this.queue._read().forEach(function (it) {
    if (it.status === 'pending' && !it.merchant_id) {
      self.queue.markExhausted(it.idempotency_key, 'merchant_unknown');
    }
  });
  // 只同步「归属于当前登录商户」的条目；其他商户的条目保留在队列里，
  // 待该商户下次登录后再同步。
  var items = this.queue._read().filter(function (it) {
    return it.status === 'pending' && it.merchant_id && it.merchant_id === currentMid;
  });

  // 如果启用分片批次传输 (batchSize > 1 或提供了 batchTransmitter)
  if ((this.batchSize > 1 || this.batchTransmitter) && items.length > 0) {
    var fifoItems = items.slice().reverse();
    var bSize = this.batchSize > 1 ? this.batchSize : 10;
    for (var b = 0; b < fifoItems.length; b += bSize) {
      var chunk = fifoItems.slice(b, b + bSize);
      var validChunk = [];
      for (var ci = 0; ci < chunk.length; ci++) {
        var cItem = chunk[ci];
        if (cItem.retry_count >= this.maxRetries) {
          this.queue.markExhausted(cItem.idempotency_key, 'max_retries');
          if (this.onResult) this.onResult({ idempotency_key: cItem.idempotency_key, status: 'failed', error: 'max_retries' });
        } else {
          if (this.batchTransmitter) {
            this.queue.markSyncing(cItem.idempotency_key);
          }
          validChunk.push(cItem);
        }
      }

      if (!validChunk.length) continue;

      if (this.batchTransmitter) {
        try {
          await this.batchTransmitter(validChunk);
          for (var si = 0; si < validChunk.length; si++) {
            this.queue.markSynced(validChunk[si].idempotency_key);
            if (this.onResult) this.onResult({ idempotency_key: validChunk[si].idempotency_key, status: 'synced' });
          }
          // 更新断点 checkpoint 为该批次最后一个条目的 key
          this.queue.setCheckpoint(validChunk[validChunk.length - 1].idempotency_key);
        } catch (err) {
          var errType = err && err.type ? err.type : 'network_error';
          if (err && Array.isArray(err.succeededKeys) && err.succeededKeys.length > 0) {
            var succeededMap = {};
            for (var sk = 0; sk < err.succeededKeys.length; sk++) {
              succeededMap[err.succeededKeys[sk]] = true;
            }
            var lastSucceededKey = null;
            for (var fi = 0; fi < validChunk.length; fi++) {
              var bKey = validChunk[fi].idempotency_key;
              if (succeededMap[bKey]) {
                this.queue.markSynced(bKey);
                if (this.onResult) this.onResult({ idempotency_key: bKey, status: 'synced' });
                lastSucceededKey = bKey;
              } else {
                this.queue.markFailed(bKey, errType);
                if (this.onResult) this.onResult({ idempotency_key: bKey, status: 'failed', error: errType });
              }
            }
            if (lastSucceededKey) {
              this.queue.setCheckpoint(lastSucceededKey);
            }
          } else {
            for (var fi2 = 0; fi2 < validChunk.length; fi2++) {
              this.queue.markFailed(validChunk[fi2].idempotency_key, errType);
              if (this.onResult) this.onResult({ idempotency_key: validChunk[fi2].idempotency_key, status: 'failed', error: errType });
            }
          }
          if (errType === 'network_error' || errType === 'server_error') {
            await this._sleep(this._backoffMs(validChunk[0].retry_count || 0));
          }
          // 断点续传：失败后保留断点在本次未成功批次前，中断后续批次，待恢复后再续传
          break;
        }
      } else {
        // 顺序分块回退模式（createWxQueueSync 默认路径）：逐条流转状态，
        // 成功立即 markSynced + 推进 checkpoint；单条失败只记该条，
        // 瞬态/会话/限流错误立即中止，保留未尝试条目为原始 pending 状态。
        var aborted = false;
        for (var vi = 0; vi < validChunk.length; vi++) {
          var vItem = validChunk[vi];
          this.queue.markSyncing(vItem.idempotency_key);
          try {
            await this.transmitter(vItem);
            this.queue.markSynced(vItem.idempotency_key);
            this.queue.setCheckpoint(vItem.idempotency_key);
            if (this.onResult) this.onResult({ idempotency_key: vItem.idempotency_key, status: 'synced' });
          } catch (seqErr) {
            var seqErrType = (seqErr && seqErr.type) ? seqErr.type : 'network_error';
            this.queue.markFailed(vItem.idempotency_key, seqErrType);
            if (this.onResult) this.onResult({ idempotency_key: vItem.idempotency_key, status: 'failed', error: seqErrType });
            if (isTransientSyncError(seqErr, seqErrType)) {
              if (seqErrType === 'network_error' || seqErrType === 'server_error') {
                await this._sleep(this._backoffMs(vItem.retry_count || 0));
              }
              aborted = true;
              break;
            }
          }
        }
        if (aborted) break;
      }
    }
    return;
  }

  // 原始单条 FIFO 模式 (Process in reverse order: oldest to newest)
  for (var i = items.length - 1; i >= 0; i--) {
    var item = items[i];
    if (item.retry_count >= this.maxRetries) {
      this.queue.markExhausted(item.idempotency_key, 'max_retries');
      if (this.onResult) this.onResult({ idempotency_key: item.idempotency_key, status: 'failed', error: 'max_retries' });
      continue;
    }
    this.queue.markSyncing(item.idempotency_key);
    try {
      await this.transmitter(item);
      this.queue.markSynced(item.idempotency_key);
      this.queue.setCheckpoint(item.idempotency_key);
      if (this.onResult) this.onResult({ idempotency_key: item.idempotency_key, status: 'synced' });
    } catch (err) {
      var errType = err && err.type ? err.type : 'network_error';
      this.queue.markFailed(item.idempotency_key, errType);
      if (this.onResult) this.onResult({ idempotency_key: item.idempotency_key, status: 'failed', error: errType });
      if (errType === 'network_error' || errType === 'server_error') {
        await this._sleep(this._backoffMs(item.retry_count || 0));
      }
    }
  }
};

SyncEngine.prototype.syncBidirectional = async function (options) {
  options = options || {};
  var results = {
    pushed: 0,
    pulled: 0,
    conflicts: [],
    error: null
  };

  var beforeCounts = this.queue.counts();
  // 1. 推送本地离线数据 (断点分片续传)
  await this.start();
  var afterCounts = this.queue.counts();
  results.pushed = beforeCounts.pending - afterCounts.pending;

  // 2. 拉取远端增量变更
  if (typeof this.puller === 'function') {
    try {
      var currentMid = this.getCurrentMerchantId ? this.getCurrentMerchantId() : null;
      var remoteUpdates = await this.puller({
        sinceTimestamp: this.lastPulledAt,
        merchantId: currentMid,
        options: options.pullParams || {}
      });

      var remoteList = Array.isArray(remoteUpdates) ? remoteUpdates : [];
      results.pulled = remoteList.length;

      // 3. 冲突消解
      if (remoteList.length > 0) {
        var localItems = options.localSnapshot || this.queue._read();
        var strategy = options.conflictStrategy || ConflictResolver.STRATEGY.LWW;
        var batchResolve = this.conflictResolver.resolveBatch(localItems, remoteList, strategy, options);

        results.conflicts = batchResolve.conflicts;
        if (batchResolve.conflicts && batchResolve.conflicts.length > 0) {
          for (var c = 0; c < batchResolve.conflicts.length; c++) {
            this.queue.recordConflict(batchResolve.conflicts[c]);
          }
        }

        if (typeof options.onMerged === 'function') {
          options.onMerged(batchResolve.merged, batchResolve.conflicts);
        }
      }
      this.lastPulledAt = Date.now();
    } catch (pullErr) {
      results.error = pullErr;
    }
  }

  return results;
};

SyncEngine.prototype.getConflictLogs = function () {
  return this.queue.getConflictLogs();
};

SyncEngine.prototype.clearConflictLogs = function () {
  this.queue.clearConflictLogs();
};

/**
 * 创建微信小程序环境的队列 + 同步引擎。
 */
function createWxQueueSync(options) {
  options = options || {};
  var storage = {
    get: function (key) { return wx.getStorageSync(key); },
    set: function (key, val) { wx.setStorageSync(key, val); },
  };
  var queue = new OfflineQueueCore({
    storage: storage,
    key: options.key || STORAGE_KEY,
    maxItems: options.maxItems || 1000,
    ttlDays: options.ttlDays || 7,
  });
  var app = getApp();
  var transmitter = options.transmitter || function (item) {
    return app.request({
      url: '/inventory/offline-sync',
      method: 'POST',
      data: { items: [item] },
    }).then(function (data) {
      var result = data && data.results && data.results[0];
      if (!result || (result.status !== 'created' && result.status !== 'duplicate')) {
        throw { type: 'business_error', result: result || null };
      }
      return result;
    });
  };
  var engine = new SyncEngine({
    queue: queue,
    transmitter: transmitter,
    // H-M02：默认按 app.getMerchantId() 过滤；测试可注入 getCurrentMerchantId。
    getCurrentMerchantId: options.getCurrentMerchantId || function () {
      var g = getApp();
      return (g && g.getMerchantId && g.getMerchantId()) || (g && g.globalData && g.globalData.merchantId) || null;
    },
    maxRetries: options.maxRetries || MAX_RETRIES,
    baseDelayMs: options.baseDelayMs || 2000,
    onResult: options.onResult,
    batchSize: options.batchSize || 10,
    batchTransmitter: options.batchTransmitter || null,
    puller: options.puller || null,
    conflictResolver: options.conflictResolver || ConflictResolver
  });
  return {
    queue: queue,
    engine: engine,
    // H-M02：入队时自动打上当前商户 ID（调用方显式传 merchant_id 时以调用方为准）
    enqueue: function (item) {
      item = item || {};
      if (!item.merchant_id) {
        var getMid = engine.getCurrentMerchantId;
        item.merchant_id = getMid ? getMid() : null;
      }
      return queue.enqueue(item);
    },
    sync: function () { return engine.start(); },
    syncBidirectional: function (pullOptions) { return engine.syncBidirectional(pullOptions); },
    counts: function () { return queue.counts(); },
    retryFailed: function (key) { return queue.retryFailed(key); },
    getConflictLogs: function () { return queue.getConflictLogs(); },
    clearConflictLogs: function () { return queue.clearConflictLogs(); },
    conflictResolver: ConflictResolver
  };
}

var _singleton = null;

function getQueue(options) {
  if (!_singleton) _singleton = createWxQueueSync(options);
  return _singleton;
}

module.exports = {
  OfflineQueueCore: OfflineQueueCore,
  SyncEngine: SyncEngine,
  createWxQueueSync: createWxQueueSync,
  getQueue: getQueue,
  uuidv4: uuidv4,
  MemoryStorage: MemoryStorage,
  SyncStorage: SyncStorage,
  IndexedDbLikeStorage: IndexedDbLikeStorage,
  ConflictResolver: ConflictResolver
};
