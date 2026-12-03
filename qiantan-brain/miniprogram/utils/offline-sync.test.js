const { describe, it } = require('node:test');
const assert = require('node:assert');
const {
  OfflineQueueCore,
  SyncEngine,
  uuidv4,
  MemoryStorage,
  SyncStorage,
  IndexedDbLikeStorage,
  ConflictResolver
} = require('./offline-sync');

function makeStorage() {
  const store = {};
  return {
    get: (k) => store[k],
    set: (k, v) => { store[k] = v; },
  };
}

describe('OfflineQueueCore', () => {
  it('enqueues and reads back pending item', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    const item = queue.enqueue({ idempotency_key: 'k1', event_type: 'sale', total_amount: 10 });
    assert.equal(item.status, 'pending');
    assert.equal(queue.counts().pending, 1);
  });

  it('throws without idempotency_key', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    assert.throws(() => queue.enqueue({ event_type: 'sale' }), /idempotency_key/);
  });

  it('marks synced and removes item', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'k2', event_type: 'sale' });
    queue.markSynced('k1');
    assert.equal(queue.counts().pending, 1);
  });

  it('markFailed increments retry_count and keeps pending', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', event_type: 'sale' });
    queue.markFailed('k1', 'network_error');
    const items = queue.storage.get(queue.key);
    assert.equal(items[0].status, 'pending');
    assert.equal(items[0].retry_count, 1);
  });

  it('prunes old items', () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage, ttlDays: 1 });
    const now = Date.now();
    storage.set(queue.key, [
      { idempotency_key: 'new', created_at: now, status: 'pending' },
      { idempotency_key: 'old', created_at: now - 2 * 24 * 60 * 60 * 1000, status: 'pending' },
    ]);
    assert.equal(queue.prune(), 1);
  });
});

describe('SyncEngine', () => {
  it('transmits pending items and marks synced', async () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'k2', merchant_id: 'm1', event_type: 'sale' });

    const transmitted = [];
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      transmitter: async (item) => { transmitted.push(item.idempotency_key); },
    });
    await engine.start();

    assert.deepStrictEqual(transmitted.sort(), ['k1', 'k2']);
    assert.equal(queue.counts().pending, 0);
  });

  it('keeps business failures in the queue instead of deleting them', async () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'biz-fail', merchant_id: 'm1', event_type: 'sale' });
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      transmitter: async () => { throw { type: 'business_error' }; },
      baseDelayMs: 1,
    });
    await engine.start();
    const items = queue.storage.get(queue.key);
    assert.equal(items.length, 1);
    assert.equal(items[0].status, 'pending');
    assert.equal(items[0].last_error, 'business_error');
  });

  it('moves exhausted records to failed and allows manual retry', async () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'dead', merchant_id: 'm1', event_type: 'sale' });
    const items = queue.storage.get(queue.key);
    items[0].retry_count = 2;
    queue.storage.set(queue.key, items);
    const engine = new SyncEngine({ queue, getCurrentMerchantId: () => 'm1', transmitter: async () => {}, maxRetries: 2 });
    await engine.start();
    assert.equal(queue.counts().failed, 1);
    assert.equal(queue.retryFailed('dead'), true);
    assert.equal(queue.counts().pending, 1);
  });

  it('marks failed on network_error and retries with backoff', async () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', merchant_id: 'm1', event_type: 'sale' });

    let attempts = 0;
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      transmitter: async () => { attempts++; throw { type: 'network_error' }; },
      baseDelayMs: 10,
    });
    await engine.start();

    assert.equal(attempts, 1); // one failure per item, queue keeps pending
    const items = queue.storage.get(queue.key);
    assert.equal(items[0].status, 'pending');
    assert.equal(items[0].retry_count, 1);
    assert.equal(items[0].last_error, 'network_error');
  });
});

describe('recoverSyncing (BUG-49)', () => {
  it('resets orphan syncing entries to pending for replay', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', merchant_id: 'm1', event_type: 'sale' });
    const items = queue.storage.get(queue.key);
    items[0].status = 'syncing'; // 进程在请求在途时被杀的残留
    queue.storage.set(queue.key, items);
    assert.equal(queue.recoverSyncing(), true);
    assert.equal(queue.counts().pending, 1);
    assert.equal(queue.counts().syncing, 0);
  });

  it('engine replays recovered syncing entry', async () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', merchant_id: 'm1', event_type: 'sale' });
    const items = queue.storage.get(queue.key);
    items[0].status = 'syncing';
    queue.storage.set(queue.key, items);
    let sent = 0;
    const engine = new SyncEngine({ queue, getCurrentMerchantId: () => 'm1', transmitter: async () => { sent++; } });
    await engine.start();
    assert.equal(sent, 1);
    assert.equal(queue.counts().total, 0); // synced 即移除
  });

  it('returns false when nothing stuck', () => {
    const queue = new OfflineQueueCore({ storage: makeStorage() });
    queue.enqueue({ idempotency_key: 'k1', merchant_id: 'm1', event_type: 'sale' });
    assert.equal(queue.recoverSyncing(), false);
  });
});

describe('uuidv4', () => {
  it('generates 36-char string with version 4', () => {
    const id = uuidv4();
    assert.equal(id.length, 36);
    assert.equal(id[14], '4');
  });
});

describe('Storage Adapters', () => {
  it('MemoryStorage get/set/remove', () => {
    const mem = new MemoryStorage({ init: 1 });
    assert.equal(mem.get('init'), 1);
    mem.set('k2', 'val2');
    assert.equal(mem.get('k2'), 'val2');
    mem.remove('k2');
    assert.equal(mem.get('k2'), undefined);
  });

  it('IndexedDbLikeStorage namespace isolation and object serialization', () => {
    const backend = new MemoryStorage();
    const idb1 = new IndexedDbLikeStorage({ namespace: 'stall_1', backend });
    const idb2 = new IndexedDbLikeStorage({ namespace: 'stall_2', backend });

    idb1.set('settings', { theme: 'dark', sound: true });
    idb2.set('settings', { theme: 'light', sound: false });

    assert.deepEqual(idb1.get('settings'), { theme: 'dark', sound: true });
    assert.deepEqual(idb2.get('settings'), { theme: 'light', sound: false });

    idb1.remove('settings');
    assert.equal(idb1.get('settings'), undefined);
    assert.deepEqual(idb2.get('settings'), { theme: 'light', sound: false });
  });
});

describe('Checkpoint & Chunked Resumption Queue', () => {
  it('saves and clears checkpoint cursor', () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    assert.equal(queue.getCheckpoint(), null);
    queue.setCheckpoint('chk_123');
    assert.equal(queue.getCheckpoint(), 'chk_123');
    queue.clearCheckpoint();
    assert.equal(queue.getCheckpoint(), null);
  });

  it('transmits in chunked batches and saves checkpoint on each batch', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    // Enqueue 4 items
    for (let i = 1; i <= 4; i++) {
      queue.enqueue({ idempotency_key: `item_${i}`, merchant_id: 'm1', event_type: 'sale', total_amount: i * 10 });
    }

    const batches = [];
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 2,
      batchTransmitter: async (chunk) => {
        batches.push(chunk.map((c) => c.idempotency_key));
      }
    });

    await engine.start();

    // 4 items with batchSize=2 -> 2 batches
    assert.equal(batches.length, 2);
    assert.equal(queue.counts().pending, 0);
    // Last checkpoint should be item_4
    assert.equal(queue.getCheckpoint(), 'item_4');
  });

  it('resumes from checkpoint when mid-stream batch fails', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    // Enqueue 4 items
    for (let i = 1; i <= 4; i++) {
      queue.enqueue({ idempotency_key: `item_${i}`, merchant_id: 'm1', event_type: 'sale' });
    }

    let batchCount = 0;
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 2,
      baseDelayMs: 1,
      batchTransmitter: async (chunk) => {
        batchCount++;
        if (batchCount === 2) {
          // Second batch fails with network error
          throw { type: 'network_error' };
        }
      }
    });

    await engine.start();

    // Batch 1 succeeded, Batch 2 failed
    assert.equal(queue.getCheckpoint(), 'item_2');
    assert.equal(queue.counts().pending, 2); // item_3 and item_4 remain pending
  });

  it('MP-006: sequential chunk partial failure on network_error only marks failing item and leaves unattempted pending', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    for (let i = 1; i <= 4; i++) {
      queue.enqueue({ idempotency_key: `item_${i}`, merchant_id: 'm1', event_type: 'sale' });
    }

    const called = [];
    const results = [];
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 3,
      baseDelayMs: 1,
      onResult: (r) => results.push(r),
      transmitter: async (item) => {
        called.push(item.idempotency_key);
        if (item.idempotency_key === 'item_2') {
          throw { type: 'network_error' };
        }
      }
    });

    await engine.start();

    assert.deepStrictEqual(called, ['item_1', 'item_2']);
    assert.equal(queue.getCheckpoint(), 'item_1');
    assert.deepStrictEqual(results, [
      { idempotency_key: 'item_1', status: 'synced' },
      { idempotency_key: 'item_2', status: 'failed', error: 'network_error' }
    ]);

    const items = queue.storage.get(queue.key);
    assert.equal(items.length, 3);
    const byKey = Object.fromEntries(items.map((it) => [it.idempotency_key, it]));
    assert.equal(byKey.item_1, undefined);
    assert.equal(byKey.item_2.status, 'pending');
    assert.equal(byKey.item_2.retry_count, 1);
    assert.equal(byKey.item_2.last_error, 'network_error');
    assert.equal(byKey.item_3.status, 'pending');
    assert.equal(byKey.item_3.retry_count, 0);
    assert.equal(byKey.item_3.last_error, undefined);
    assert.equal(byKey.item_4.status, 'pending');
    assert.equal(byKey.item_4.retry_count, 0);
    assert.deepStrictEqual(queue.counts(), { pending: 3, syncing: 0, failed: 0, total: 3 });
  });

  it('MP-006: unattempted item with retry_count === maxRetries - 1 is not prematurely exhausted', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    queue.enqueue({ idempotency_key: 'item_1', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_2', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_3', merchant_id: 'm1', event_type: 'sale' });

    const stored = queue.storage.get(queue.key);
    stored.find((it) => it.idempotency_key === 'item_3').retry_count = 1;
    queue.storage.set(queue.key, stored);

    let failSecond = true;
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 3,
      maxRetries: 2,
      baseDelayMs: 1,
      transmitter: async (item) => {
        if (item.idempotency_key === 'item_2' && failSecond) {
          throw { type: 'network_error' };
        }
      }
    });

    await engine.start();

    let remaining = queue.storage.get(queue.key);
    let item3 = remaining.find((it) => it.idempotency_key === 'item_3');
    assert.ok(item3);
    assert.equal(item3.status, 'pending');
    assert.equal(item3.retry_count, 1);

    failSecond = false;
    await engine.start();
    assert.deepStrictEqual(queue.counts(), { pending: 0, syncing: 0, failed: 0, total: 0 });
  });

  it('MP-006: item-level business_error continues to subsequent items in sequential chunk mode', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    queue.enqueue({ idempotency_key: 'item_1', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_2', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_3', merchant_id: 'm1', event_type: 'sale' });

    const called = [];
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 3,
      baseDelayMs: 1,
      transmitter: async (item) => {
        called.push(item.idempotency_key);
        if (item.idempotency_key === 'item_2') {
          throw { type: 'business_error', statusCode: 422 };
        }
      }
    });

    await engine.start();

    assert.deepStrictEqual(called, ['item_1', 'item_2', 'item_3']);
    const remaining = queue.storage.get(queue.key);
    assert.equal(remaining.length, 1);
    assert.equal(remaining[0].idempotency_key, 'item_2');
    assert.equal(remaining[0].status, 'pending');
    assert.equal(remaining[0].retry_count, 1);
    assert.equal(remaining[0].last_error, 'business_error');
    assert.equal(queue.getCheckpoint(), 'item_3');
  });

  it('MP-006: auth_expired aborts sequential chunk immediately without sleeping or burning unattempted retries', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    queue.enqueue({ idempotency_key: 'item_1', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_2', merchant_id: 'm1', event_type: 'sale' });
    queue.enqueue({ idempotency_key: 'item_3', merchant_id: 'm1', event_type: 'sale' });

    let slept = false;
    const called = [];
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      batchSize: 3,
      baseDelayMs: 5000,
      transmitter: async (item) => {
        called.push(item.idempotency_key);
        if (item.idempotency_key === 'item_2') {
          throw { type: 'auth_expired', statusCode: 401 };
        }
      }
    });
    engine._sleep = async () => { slept = true; };

    await engine.start();

    assert.equal(slept, false);
    assert.deepStrictEqual(called, ['item_1', 'item_2']);
    const remaining = queue.storage.get(queue.key);
    const byKey = Object.fromEntries(remaining.map((it) => [it.idempotency_key, it]));
    assert.equal(byKey.item_2.status, 'pending');
    assert.equal(byKey.item_2.retry_count, 1);
    assert.equal(byKey.item_2.last_error, 'auth_expired');
    assert.equal(byKey.item_3.status, 'pending');
    assert.equal(byKey.item_3.retry_count, 0);
  });
});

describe('ConflictResolver', () => {
  it('resolves with LWW strategy based on timestamps', () => {
    const localDoc = { id: 'p1', price: 5.0, updated_at: '2026-11-18T10:00:00Z' };
    const remoteDoc = { id: 'p1', price: 6.0, updated_at: '2026-11-18T10:05:00Z' };

    const res = ConflictResolver.resolve(localDoc, remoteDoc, ConflictResolver.STRATEGY.LWW);
    assert.equal(res.hasConflict, true);
    assert.equal(res.winner, 'remote');
    assert.equal(res.resolved.price, 6.0);
  });

  it('resolves with FIELD_MERGE with custom field rules', () => {
    const localDoc = {
      order_id: 'ord_1',
      status: 'paid', // local moved to paid
      notes: '熟客少放辣',
      total_amount: 30
    };
    const remoteDoc = {
      order_id: 'ord_1',
      status: 'pending', // remote still pending
      notes: '早市预定',
      total_amount: 30
    };

    const fieldRules = {
      status: 'status_forward_only',
      notes: 'notes_concat'
    };

    const res = ConflictResolver.resolve(localDoc, remoteDoc, ConflictResolver.STRATEGY.FIELD_MERGE, { fieldRules });
    assert.equal(res.hasConflict, true);
    assert.equal(res.resolved.status, 'paid'); // status forwarded to paid
    assert.ok(res.resolved.notes.includes('早市预定'));
    assert.ok(res.resolved.notes.includes('熟客少放辣'));
  });

  it('resolves with DELTA_MERGE for incremental numeric updates', () => {
    const localStock = { product_id: 'spinach', sold_count: 5 };
    const remoteStock = { product_id: 'spinach', sold_count: 20 };

    const res = ConflictResolver.resolve(localStock, remoteStock, ConflictResolver.STRATEGY.DELTA_MERGE);
    assert.equal(res.resolved.sold_count, 25);
  });

  it('resolveBatch merges local and remote documents and audits conflicts', () => {
    const localList = [
      { idempotency_key: 'd1', val: 10, updated_at: '2026-11-18T10:00:00Z' },
      { idempotency_key: 'd2', val: 20, updated_at: '2026-11-18T10:00:00Z' }
    ];
    const remoteList = [
      { idempotency_key: 'd2', val: 25, updated_at: '2026-11-18T10:10:00Z' },
      { idempotency_key: 'd3', val: 30, updated_at: '2026-11-18T10:00:00Z' }
    ];

    const batch = ConflictResolver.resolveBatch(localList, remoteList, ConflictResolver.STRATEGY.LWW);
    assert.equal(batch.merged.length, 3);
    assert.equal(batch.conflicts.length, 1);
    assert.equal(batch.conflicts[0].id, 'd2');
  });
});

describe('Bidirectional Sync Engine', () => {
  it('executes push, pull, conflict resolution and records conflict logs', async () => {
    const storage = makeStorage();
    const queue = new OfflineQueueCore({ storage });
    queue.enqueue({ idempotency_key: 'push_1', merchant_id: 'm1', total_amount: 100, updated_at: '2026-11-18T10:00:00Z' });

    let remotePulled = false;
    const engine = new SyncEngine({
      queue,
      getCurrentMerchantId: () => 'm1',
      transmitter: async () => {},
      puller: async () => {
        remotePulled = true;
        return [
          { idempotency_key: 'push_1', total_amount: 120, updated_at: '2026-11-18T10:05:00Z' }
        ];
      }
    });

    const res = await engine.syncBidirectional({
      conflictStrategy: ConflictResolver.STRATEGY.LWW,
      localSnapshot: [
        { idempotency_key: 'push_1', total_amount: 100, updated_at: '2026-11-18T10:00:00Z' }
      ]
    });

    assert.equal(remotePulled, true);
    assert.equal(res.pulled, 1);
    assert.equal(res.conflicts.length, 1);
    // Conflict log recorded in queue
    const logs = queue.getConflictLogs();
    assert.equal(logs.length, 1);
    assert.equal(logs[0].id, 'push_1');
  });
});
