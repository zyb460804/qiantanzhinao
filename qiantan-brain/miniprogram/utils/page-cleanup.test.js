const { describe, it } = require('node:test');
const assert = require('node:assert');
const pageCleanup = require('./page-cleanup');

describe('page-cleanup · 页面卸载定时器与监听清理', () => {
  it('handles null/undefined page instance gracefully', () => {
    assert.deepEqual(pageCleanup.cleanup(null), { timers: 0, listener: false });
    assert.deepEqual(pageCleanup.cleanup(undefined), { timers: 0, listener: false });
    assert.equal(pageCleanup.clearTimers(null), 0);
  });

  it('clears active setTimeout / setInterval numeric handles and resets fields to null', () => {
    let timeoutFired = false;
    let intervalFired = false;
    const tId = setTimeout(() => { timeoutFired = true; }, 500);
    const iId = setInterval(() => { intervalFired = true; }, 500);

    const mockPage = {
      _pollTimer: tId,
      _clockTimer: iId,
      _compareSkuTimer: 9999, // non-existent numeric id is also safe
    };

    const cleared = pageCleanup.clearTimers(mockPage);
    assert.equal(cleared, 3);
    assert.strictEqual(mockPage._pollTimer, null);
    assert.strictEqual(mockPage._clockTimer, null);
    assert.strictEqual(mockPage._compareSkuTimer, null);

    // Verify timers never fired
    assert.strictEqual(timeoutFired, false);
    assert.strictEqual(intervalFired, false);
  });

  it('invokes .cancel() on stream object handles (_saysTimerId, _typingTimerId)', () => {
    let streamCancelled = false;
    let typingCancelled = false;

    const mockPage = {
      _saysTimerId: {
        cancel: () => { streamCancelled = true; }
      },
      _typingTimerId: {
        cancel: () => { typingCancelled = true; }
      }
    };

    const res = pageCleanup.cleanup(mockPage);
    assert.equal(res.timers, 2);
    assert.strictEqual(streamCancelled, true);
    assert.strictEqual(typingCancelled, true);
    assert.strictEqual(mockPage._saysTimerId, null);
    assert.strictEqual(mockPage._typingTimerId, null);
  });

  it('cleans up _netListener and calls wx.offNetworkStatusChange', () => {
    let unhookedListener = null;
    global.wx = {
      offNetworkStatusChange: (fn) => { unhookedListener = fn; }
    };

    const myListener = () => {};
    const mockPage = {
      _netListener: myListener,
      _skeletonTimer: setTimeout(() => {}, 1000)
    };

    const res = pageCleanup.cleanup(mockPage);
    assert.strictEqual(res.listener, true);
    assert.strictEqual(unhookedListener, myListener);
    assert.strictEqual(mockPage._netListener, null);
    assert.strictEqual(mockPage._skeletonTimer, null);

    delete global.wx;
  });

  it('tolerates individual timer cancel exceptions without aborting subsequent cleanup', () => {
    const mockPage = {
      _anchorTimer: {
        cancel: () => { throw new Error('cancel failed'); }
      },
      _backTimer: setTimeout(() => {}, 1000)
    };

    const cleared = pageCleanup.clearTimers(mockPage);
    assert.equal(cleared, 1);
    assert.strictEqual(mockPage._anchorTimer, null);
    assert.strictEqual(mockPage._backTimer, null);
  });

  it('contains all required lifecycle timer keys in whitelist', () => {
    const expectedKeys = [
      '_clockTimer', '_skeletonTimer', '_loadTimer', '_deactivateBackTimer',
      '_compareSkuTimer', '_skuSearchTimer', '_backTimer', '_eslPreviewTimer',
      '_pullFallbackTimer', '_customerOrderTimer', '_saysTimerId', '_typingTimerId', '_orderKwTimer',
      '_paymentBannerTimer', '_undoTimer', '_pollTimer'
    ];
    for (const key of expectedKeys) {
      assert.ok(pageCleanup.TIMER_KEYS.includes(key), `Missing key in TIMER_KEYS: ${key}`);
    }
  });

  it('cleans up dictionary-style _itemSaveTimers map on purchase page unload', () => {
    let fired = false;
    const t1 = setTimeout(() => { fired = true; }, 500);
    const mockPage = {
      _itemSaveTimers: { item_1: t1 }
    };
    const cleared = pageCleanup.clearTimers(mockPage);
    assert.strictEqual(cleared, 1);
    assert.deepStrictEqual(mockPage._itemSaveTimers, {});
    assert.strictEqual(fired, false);
  });
});
