/**
 * 防重复提交与结账防抖防重锁 (Checkout Guard & Idempotency Lock)
 * 解决移动端弱网、高频触控、连击导致的重复扣减库存、重复生成订单问题。
 */
var activeLocks = Object.create(null);

/**
 * 尝试获取防重锁
 * @param {string} key 锁标识（如 'pos_checkout', 'order_submit'）
 * @param {number} [timeoutMs=3000] 自动超时释放时间（毫秒，默认 3000ms 兜底）
 * @returns {boolean} true 表示获取成功；false 表示已被锁定（防连击）
 */
function acquire(key, timeoutMs) {
  if (!key || typeof key !== 'string') return false;
  var ttl = typeof timeoutMs === 'number' && timeoutMs > 0 ? timeoutMs : 3000;
  var now = Date.now();
  var expireAt = activeLocks[key];
  if (typeof expireAt === 'number' && expireAt > now) {
    return false;
  }
  activeLocks[key] = now + ttl;
  return true;
}

/**
 * 主动释放防重锁
 * @param {string} key
 */
function release(key) {
  if (key && typeof activeLocks[key] === 'number') {
    delete activeLocks[key];
  }
}

/**
 * 查询是否处于锁定中
 * @param {string} key
 * @returns {boolean}
 */
function isLocked(key) {
  if (!key || typeof activeLocks[key] !== 'number') return false;
  if (activeLocks[key] <= Date.now()) {
    delete activeLocks[key];
    return false;
  }
  return true;
}

/**
 * 清除所有锁（单元测试或商户切换时调用）
 */
function clearAll() {
  activeLocks = Object.create(null);
}

/**
 * 生成符合标准规范的客户端幂等 Key
 * @param {string} [prefix='req']
 * @returns {string}
 */
function generateIdempotencyKey(prefix) {
  var p = prefix || 'req';
  var ts = Date.now().toString(36);
  var rand = Math.random().toString(36).substring(2, 10);
  return p + '_' + ts + '_' + rand;
}

/**
 * 包装异步操作，自动获取锁并在此操作完成时释放
 * @param {Function} asyncFn 返回 Promise 的异步函数
 * @param {string} key
 * @param {number} [timeoutMs=3000]
 * @returns {Promise<any>}
 */
function wrap(asyncFn, key, timeoutMs) {
  if (!acquire(key, timeoutMs)) {
    return Promise.reject(new Error('REQUEST_IN_FLIGHT'));
  }
  try {
    var res = asyncFn();
    if (res && typeof res.then === 'function') {
      return res.then(
        function (val) {
          release(key);
          return val;
        },
        function (err) {
          release(key);
          throw err;
        }
      );
    }
    release(key);
    return Promise.resolve(res);
  } catch (err) {
    release(key);
    return Promise.reject(err);
  }
}

module.exports = {
  acquire: acquire,
  release: release,
  isLocked: isLocked,
  clearAll: clearAll,
  generateIdempotencyKey: generateIdempotencyKey,
  wrap: wrap
};
