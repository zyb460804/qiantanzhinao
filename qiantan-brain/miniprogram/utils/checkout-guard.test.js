const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const guard = require('./checkout-guard');

describe('checkout-guard · 防重复提交与幂等锁', () => {
  beforeEach(() => {
    guard.clearAll();
  });

  it('获取未占用的锁返回 true，重复获取返回 false', () => {
    const ok1 = guard.acquire('test_key', 1000);
    assert.equal(ok1, true);
    assert.equal(guard.isLocked('test_key'), true);

    const ok2 = guard.acquire('test_key', 1000);
    assert.equal(ok2, false);
  });

  it('主动 release 后可以立即再次 acquire', () => {
    assert.equal(guard.acquire('order_lock'), true);
    assert.equal(guard.isLocked('order_lock'), true);

    guard.release('order_lock');
    assert.equal(guard.isLocked('order_lock'), false);
    assert.equal(guard.acquire('order_lock'), true);
  });

  it('超时时间到期后锁自动释放', async () => {
    assert.equal(guard.acquire('fast_lock', 40), true);
    assert.equal(guard.isLocked('fast_lock'), true);

    await new Promise((r) => setTimeout(r, 60));
    assert.equal(guard.isLocked('fast_lock'), false);
    assert.equal(guard.acquire('fast_lock', 40), true);
  });

  it('非法或空 key 安全返回 false，不抛异常', () => {
    assert.equal(guard.acquire(''), false);
    assert.equal(guard.acquire(null), false);
    assert.equal(guard.acquire(undefined), false);
    assert.equal(guard.isLocked(''), false);
    assert.equal(guard.isLocked(null), false);
  });

  it('generateIdempotencyKey 生成唯一且带前缀的标识符', () => {
    const k1 = guard.generateIdempotencyKey('ord');
    const k2 = guard.generateIdempotencyKey('ord');
    assert.ok(k1.startsWith('ord_'));
    assert.ok(k2.startsWith('ord_'));
    assert.notEqual(k1, k2);
  });

  it('wrap 保证并发调用被拦截并自动在完成时释放锁', async () => {
    let callCount = 0;
    const task = () =>
      new Promise((resolve) => {
        callCount += 1;
        setTimeout(() => resolve('done'), 50);
      });

    const p1 = guard.wrap(task, 'async_action', 500);
    const p2 = guard.wrap(task, 'async_action', 500);

    const [res1, res2] = await Promise.allSettled([p1, p2]);
    assert.equal(res1.status, 'fulfilled');
    assert.equal(res1.value, 'done');
    assert.equal(res2.status, 'rejected');
    assert.equal(res2.reason.message, 'REQUEST_IN_FLIGHT');
    assert.equal(callCount, 1);

    // 完成后锁已释放
    assert.equal(guard.isLocked('async_action'), false);
  });

  it('wrap 在异常抛出时仍能确保释放锁', async () => {
    const errorTask = () =>
      new Promise((_, reject) => {
        setTimeout(() => reject(new Error('NETWORK_TIMEOUT')), 30);
      });

    await assert.rejects(
      () => guard.wrap(errorTask, 'err_action', 500),
      /NETWORK_TIMEOUT/
    );

    assert.equal(guard.isLocked('err_action'), false);
    assert.equal(guard.acquire('err_action'), true);
  });

  it('Object 原型链属性名（toString、valueOf、hasOwnProperty 等）不会导致误锁定或死锁', () => {
    assert.equal(guard.isLocked('toString'), false);
    assert.equal(guard.acquire('toString', 500), true);
    assert.equal(guard.isLocked('toString'), true);
    guard.release('toString');
    assert.equal(guard.isLocked('toString'), false);

    assert.equal(guard.isLocked('hasOwnProperty'), false);
    assert.equal(guard.acquire('hasOwnProperty', 500), true);
    guard.release('hasOwnProperty');
    assert.equal(guard.isLocked('hasOwnProperty'), false);
  });
});
