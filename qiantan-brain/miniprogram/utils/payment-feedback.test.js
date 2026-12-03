const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert');
const fb = require('./payment-feedback');

function mockWx(overrides) {
  const store = {};
  global.wx = Object.assign({
    getStorageSync: (k) => store[k],
    setStorageSync: (k, v) => { store[k] = v; },
    vibrateShort: () => {},
  }, overrides || {});
  return store;
}

describe('payment feedback amount formatting', () => {
  it('keeps meaningful decimals and trims trailing zeros', () => {
    assert.equal(fb.formatAmount(12), '12');
    assert.equal(fb.formatAmount(12.5), '12.5');
    assert.equal(fb.formatAmount(12.34), '12.34');
    assert.equal(fb.formatAmount(0), '0');
  });

  it('guards invalid and negative values', () => {
    assert.equal(fb.formatAmount(null), '0');
    assert.equal(fb.formatAmount('abc'), '0');
    assert.equal(fb.formatAmount(-5), '0');
    assert.equal(fb.formatAmount(Infinity), '0');
  });
});

describe('payment feedback switch', () => {
  beforeEach(() => mockWx());

  it('defaults to enabled', () => {
    assert.equal(fb.isEnabled(), true);
  });

  it('persists an explicit disable', () => {
    assert.equal(fb.setEnabled(false), false);
    assert.equal(fb.isEnabled(), false);
    assert.equal(fb.setEnabled(true), true);
  });

  it('falls back to enabled when storage throws', () => {
    mockWx({ getStorageSync: () => { throw new Error('storage disabled'); } });
    assert.equal(fb.isEnabled(), true);
  });
});

describe('payment feedback announce', () => {
  it('always gives visual + haptic feedback even when TTS plugin is unavailable', async () => {
    mockWx();
    let visual = null;
    const r = await fb.announce(28.5, (v) => { visual = v; });
    assert.equal(r.spoken, false);
    assert.equal(r.vibrated, true);
    assert.equal(r.text, '本店收款28.5元');
    assert.deepEqual(visual, { amount: '28.5', text: '本店收款28.5元' });
  });

  it('never claims to be an official WeChat Pay arrival notice', async () => {
    mockWx();
    const r = await fb.announce(100);
    assert.ok(r.text.startsWith('本店收款'));
    assert.ok(!/微信支付|到账通知|官方/.test(r.text));
  });

  it('still gives deterministic feedback when voice is switched off', async () => {
    mockWx();
    fb.setEnabled(false);
    let called = 0;
    const r = await fb.announce(9, () => { called += 1; });
    assert.equal(called, 1);
    assert.equal(r.vibrated, true);
    assert.equal(r.spoken, false);
  });

  it('does not throw when visual callback throws', async () => {
    mockWx();
    const r = await fb.announce(5, () => { throw new Error('page destroyed'); });
    assert.equal(r.vibrated, true);
  });
});
