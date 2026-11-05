const { describe, it } = require('node:test');
const assert = require('node:assert');
const posOffline = require('./pos-offline');

function makeStorage(initial) {
  let store = { pendingPosOrders: initial || [] };
  return {
    get: (k) => store[k],
    set: (k, v) => { store[k] = v; },
    dump: () => store.pendingPosOrders,
  };
}

function order(id, extra) {
  return Object.assign({
    client_id: id,
    merchant_id: 'm1',
    payment_method: 'cash',
    discount_amount: 0,
    items: [{ product_id: 'p1', quantity: 1, unit_price: 2 }],
    payable: 2,
    status: 'pending',
  }, extra || {});
}

describe('pos-offline enqueue (BUG-39)', () => {
  it('prepends order and dedupes by client_id', () => {
    const storage = makeStorage([order('old')]);
    const res = posOffline.enqueue(order('new'), storage);
    assert.deepEqual(res, { dropped: 0, duplicated: false });
    assert.equal(storage.dump()[0].client_id, 'new');
    const dup = posOffline.enqueue(order('new'), storage);
    assert.equal(dup.duplicated, true);
    assert.equal(storage.dump().length, 2);
  });

  it('caps queue at MAX_ITEMS and drops the oldest', () => {
    const initial = [];
    for (let i = 0; i < posOffline.MAX_ITEMS; i++) initial.push(order('o' + i));
    const storage = makeStorage(initial);
    const res = posOffline.enqueue(order('fresh'), storage);
    assert.equal(res.dropped, 1);
    const list = storage.dump();
    assert.equal(list.length, posOffline.MAX_ITEMS);
    assert.equal(list[0].client_id, 'fresh');
    assert.equal(list[list.length - 1].client_id, 'o' + (posOffline.MAX_ITEMS - 2));
  });
});

describe('pos-offline counts', () => {
  it('counts only current merchant, includes orphan as failed', () => {
    const storage = makeStorage([
      order('a'),
      order('b', { status: 'failed' }),
      order('c', { merchant_id: 'm2' }),
      order('d', { merchant_id: null }),
    ]);
    const stats = posOffline.counts('m1', storage);
    assert.deepEqual(stats, { pending: 1, failed: 2 });
  });
});

describe('pos-offline sync', () => {
  it('posts each pending order and removes it on success', async () => {
    const storage = makeStorage([order('a'), order('b')]);
    const posted = [];
    const onSynced = [];
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: (opts) => { posted.push(opts); return Promise.resolve({}); },
      onSynced: (o) => onSynced.push(o.client_id),
    });
    assert.equal(posted.length, 2);
    assert.equal(posted[0].url, '/pos/orders');
    assert.equal(posted[0].data.client_id, 'a');
    assert.equal(stats.synced, 2);
    assert.equal(stats.pending, 0);
    assert.deepEqual(onSynced, ['a', 'b']);
    assert.equal(storage.dump().length, 0);
  });

  it('marks business failures as failed and keeps them', async () => {
    const storage = makeStorage([order('a')]);
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: () => Promise.reject({ type: 'business_error', body: { detail: '库存不足' } }),
    });
    assert.equal(stats.failed, 1);
    assert.equal(stats.pending, 0);
    const left = storage.dump()[0];
    assert.equal(left.status, 'failed');
    assert.equal(left.error, '库存不足');
    assert.equal(posOffline.counts('m1', storage).failed, 1);
  });

  it('stops on network error and leaves remaining orders pending', async () => {
    const storage = makeStorage([order('a'), order('b')]);
    let calls = 0;
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: () => { calls += 1; return Promise.reject({ type: 'network_error' }); },
    });
    assert.equal(calls, 1);
    assert.equal(stats.pending, 2);
    assert.equal(storage.dump().length, 2);
  });

  it('keeps orders pending when login expired (not a data problem)', async () => {
    const storage = makeStorage([order('a')]);
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: () => Promise.reject({ type: 'auth_expired', statusCode: 401 }),
    });
    assert.equal(stats.failed, 0);
    assert.equal(stats.pending, 1);
    assert.equal(storage.dump()[0].status, 'pending');
  });

  it('marks legacy orders without merchant as failed', async () => {
    const storage = makeStorage([order('a', { merchant_id: null })]);
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: () => Promise.resolve({}),
    });
    assert.equal(stats.synced, 0);
    assert.equal(storage.dump()[0].status, 'failed');
  });

  it('skips orders belonging to another merchant', async () => {
    const storage = makeStorage([order('a', { merchant_id: 'm2' })]);
    let calls = 0;
    const stats = await posOffline.sync({
      merchantId: 'm1',
      storage,
      request: () => { calls += 1; return Promise.resolve({}); },
    });
    assert.equal(calls, 0);
    assert.equal(stats.synced, 0);
    assert.equal(storage.dump().length, 1);
  });
});
