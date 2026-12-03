const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert');
const broadcast = require('./broadcast');

function mockWx(overrides) {
  const store = {};
  global.wx = Object.assign({
    getStorageSync: (k) => store[k],
    setStorageSync: (k, v) => { store[k] = v; },
    vibrateShort: () => {},
  }, overrides || {});
  return store;
}

describe('broadcast engine · event constants and audio switch', () => {
  beforeEach(() => mockWx());

  it('exposes defined event keys', () => {
    assert.strictEqual(broadcast.EVENTS.PAYMENT_RECEIVED, 'PAYMENT_RECEIVED');
    assert.strictEqual(broadcast.EVENTS.CUSTOMER_ORDER, 'CUSTOMER_ORDER');
    assert.strictEqual(broadcast.EVENTS.TARGET_ACHIEVED, 'TARGET_ACHIEVED');
    assert.strictEqual(broadcast.EVENTS.DAILY_BRIEFING, 'DAILY_BRIEFING');
    assert.strictEqual(broadcast.EVENTS.VOICE_ASSIST, 'VOICE_ASSIST');
  });

  it('defaults audio to enabled', () => {
    assert.strictEqual(broadcast.isAudioEnabled(), true);
  });

  it('toggles audio enabled state and persists in storage', () => {
    assert.strictEqual(broadcast.setAudioEnabled(false), false);
    assert.strictEqual(broadcast.isAudioEnabled(), false);
    assert.strictEqual(broadcast.setAudioEnabled(true), true);
    assert.strictEqual(broadcast.isAudioEnabled(), true);
  });

  it('handles storage errors gracefully', () => {
    mockWx({ getStorageSync: () => { throw new Error('storage disabled'); } });
    assert.strictEqual(broadcast.isAudioEnabled(), true);
  });
});

describe('broadcast engine · message formatting and listeners', () => {
  beforeEach(() => mockWx());

  it('formats payment received announcement correctly', async () => {
    let visual = null;
    const res = await broadcast.announcePayment(36.5, (v) => { visual = v; });
    assert.strictEqual(res.text, '本店收款36.5元');
    assert.strictEqual(res.vibrated, true);
    assert.deepEqual(visual, { amount: '36.5', text: '本店收款36.5元' });
  });

  it('formats target achieved announcement correctly', async () => {
    const res = await broadcast.announceTarget(1000);
    assert.ok(res.text.includes('1000元'));
    assert.ok(res.text.includes('达成经营目标'));
    assert.strictEqual(res.vibrated, true);
  });

  it('formats customer order announcement correctly', async () => {
    const res = await broadcast.announceOrder({ orderId: 'O-101' });
    assert.strictEqual(res.text, '新到顾客自助点单，请及时确认');
    assert.strictEqual(res.vibrated, true);
  });

  it('formats daily briefing announcement correctly', async () => {
    const res = await broadcast.announceBriefing('今日早市阳光充足，客流预计增加');
    assert.strictEqual(res.text, '今日早市阳光充足，客流预计增加');
    assert.strictEqual(res.vibrated, true);
  });

  it('triggers registered listeners and allows unbinding', async () => {
    const events = [];
    const unsubscribe = broadcast.onBroadcast((data) => {
      events.push(data);
    });

    await broadcast.broadcast(broadcast.EVENTS.PAYMENT_RECEIVED, { amount: 15.8 });
    assert.strictEqual(events.length, 1);
    assert.strictEqual(events[0].event, 'PAYMENT_RECEIVED');
    assert.strictEqual(events[0].amount, '15.8');
    assert.strictEqual(events[0].text, '本店收款15.8元');

    unsubscribe();
    await broadcast.broadcast(broadcast.EVENTS.TARGET_ACHIEVED, { amount: 500 });
    assert.strictEqual(events.length, 1, 'Unsubscribed listener should not receive subsequent events');
  });

  it('handles voice assistance for elder mode actions', async () => {
    let captured = null;
    broadcast.onBroadcast((data) => { captured = data; });
    const res = await broadcast.speakAssistance('录入菠菜两斤');
    assert.strictEqual(res.text, '录入菠菜两斤');
    assert.strictEqual(captured.event, 'VOICE_ASSIST');
    assert.strictEqual(captured.text, '录入菠菜两斤');
  });
});
