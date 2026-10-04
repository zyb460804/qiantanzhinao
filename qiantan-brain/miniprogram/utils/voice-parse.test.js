const { describe, it } = require('node:test');
const assert = require('node:assert');

const {
  CONFIDENT_THRESHOLD,
  extractEvents,
  isUnrecognizableEvent,
  decideParsedState,
} = require('./voice-parse');

// 五类事件的典型后端样例（与 voice 页 typeOptions 枚举一致）
function sampleEvent(type, overrides) {
  const base = {
    event_type: type,
    product: '土豆',
    quantity: 20,
    unit: '斤',
    total_amount: 40,
    confidence: 0.95,
    voice_log_id: 'log-' + type,
  };
  if (type === 'expense' || type === 'credit') {
    // 支出/赊账类契约通常无数量的 strong 要求：expense 只有金额；credit 有客户名
    delete base.quantity;
    delete base.unit;
  }
  if (type === 'credit') base.party_name = '老王';
  return Object.assign(base, overrides || {});
}

describe('extractEvents', () => {
  it('normalizes all five event types (purchase/sale/waste/expense/credit) from events[]', () => {
    const types = ['purchase', 'sale', 'waste', 'expense', 'credit'];
    const data = { events: types.map((t) => sampleEvent(t)) };
    const list = extractEvents(data);
    assert.equal(list.length, 5);
    list.forEach((ev, i) => {
      assert.equal(ev.event_type, types[i]);
      assert.equal(ev._key, 'log-' + types[i]);
      assert.equal(ev._confirmed, false);
    });
    // 字段原样透传（credit 的 party_name 不丢）
    const credit = list[4];
    assert.equal(credit.party_name, '老王');
    assert.equal(credit.total_amount, 40);
    assert.equal(credit.quantity, undefined);
  });

  it('single parsed object is wrapped into a one-element array', () => {
    const list = extractEvents({ parsed: sampleEvent('purchase') });
    assert.equal(list.length, 1);
    assert.equal(list[0].event_type, 'purchase');
    assert.equal(list[0]._key, 'log-purchase');
    assert.equal(list[0]._confirmed, false);
  });

  it('legacy data.event field is accepted as single-event payload', () => {
    const list = extractEvents({ event: sampleEvent('sale') });
    assert.equal(list.length, 1);
    assert.equal(list[0].event_type, 'sale');
  });

  it('backfills voice_log_id from outer data and uses it as _key', () => {
    const list = extractEvents({
      voice_log_id: 'outer-1',
      events: [{ event_type: 'purchase', product: '白菜' }],
    });
    assert.equal(list[0].voice_log_id, 'outer-1');
    assert.equal(list[0]._key, 'outer-1');
  });

  it('falls back to positional _key when no voice_log_id anywhere (single → ev-0)', () => {
    const single = extractEvents({ parsed: { event_type: 'sale', product: '白菜' } });
    assert.equal(single[0]._key, 'ev-0');
    const multi = extractEvents({
      events: [{ product: 'a' }, null, { product: 'b' }],
    });
    assert.equal(multi.length, 2); // null 项被跳过
    assert.equal(multi[0]._key, 'ev-0');
    assert.equal(multi[1]._key, 'ev-2'); // 序号跟原数组位置一致
  });

  it('returns [] for null/empty/irrelevant payloads', () => {
    assert.equal(extractEvents(null).length, 0);
    assert.equal(extractEvents({}).length, 0);
    assert.equal(extractEvents({ events: [] }).length, 0);
    assert.equal(extractEvents({ asr_text: '哈哈哈' }).length, 0);
  });

  it('does shallow copy — source objects are untouched', () => {
    const raw = { event_type: 'sale', product: '土豆', voice_log_id: 'v9' };
    const data = { events: [raw] };
    extractEvents(data);
    assert.deepEqual(Object.keys(raw).sort(), ['event_type', 'product', 'voice_log_id']);
  });
});

describe('isUnrecognizableEvent', () => {
  it('true for null/empty event (QA-36)', () => {
    assert.equal(isUnrecognizableEvent(null), true);
    assert.equal(isUnrecognizableEvent({}), true);
  });

  it('false when product plus qty-or-amount present and confidence ≥ 0.8', () => {
    assert.equal(isUnrecognizableEvent(sampleEvent('purchase')), false);
    // 支出类：只有 total_amount（quantity 缺失不影响）
    assert.equal(isUnrecognizableEvent(sampleEvent('expense')), false);
    // credit：有商品 + 金额 + 客户名，无数量的 strong 要求
    assert.equal(isUnrecognizableEvent(sampleEvent('credit')), false);
  });

  it('true when product/qty/amount all missing', () => {
    assert.equal(isUnrecognizableEvent({ confidence: 0.95 }), true);
    assert.equal(isUnrecognizableEvent({ product: '', quantity: '', total_amount: null, confidence: 0.95 }), true);
  });

  it('confidence boundary: 0.8 passes, 0.79 and missing fail', () => {
    assert.equal(isUnrecognizableEvent(sampleEvent('sale', { confidence: 0.8 })), false);
    assert.equal(isUnrecognizableEvent(sampleEvent('sale', { confidence: 0.79 })), true);
    assert.equal(isUnrecognizableEvent(sampleEvent('sale', { confidence: undefined })), true);
    assert.equal(isUnrecognizableEvent(sampleEvent('sale', { confidence: '0.9' })), false); // 数值字符串可解析
  });
});

describe('decideParsedState', () => {
  it('empty payload → error state with no events', () => {
    const r = decideParsedState(null);
    assert.equal(r.events.length, 0);
    assert.equal(r.state, 'error');
    assert.equal(r.warning, '');
    assert.equal(r.unrecognized, false);
  });

  it('single confident event → success (defaultState passthrough)', () => {
    const r = decideParsedState({ parsed: sampleEvent('purchase') }, 'success');
    assert.equal(r.state, 'success');
    assert.equal(r.unrecognized, false);
    // 未传 defaultState 时单条高置信同样落 success
    assert.equal(decideParsedState({ parsed: sampleEvent('sale') }).state, 'success');
  });

  it('single low-confidence event → confirm_needed + default warning (QA-36)', () => {
    const r = decideParsedState({ parsed: sampleEvent('waste', { confidence: 0.6 }) }, 'success');
    assert.equal(r.state, 'confirm_needed');
    assert.equal(r.unrecognized, true);
    assert.equal(r.warning, '这句没认出有效内容（缺商品/数量/金额），请点「修改内容」补全，或重新说一遍');
  });

  it('single event with missing_fields → confirm_needed but not "unrecognized"', () => {
    const r = decideParsedState({ parsed: sampleEvent('purchase', { missing_fields: ['quantity'] }) });
    assert.equal(r.state, 'confirm_needed');
    assert.equal(r.unrecognized, false);
    assert.equal(r.warning, '');
  });

  it('backend warning passthrough — never overridden', () => {
    const r = decideParsedState({
      parsed: sampleEvent('sale', { confidence: 0.5 }),
      warning: '部分内容没听清',
    });
    assert.equal(r.warning, '部分内容没听清');
  });

  it('multi-intent: all confident → success; any low confidence → confirm_needed', () => {
    const ok = decideParsedState({
      events: [sampleEvent('purchase'), sampleEvent('sale', { voice_log_id: 'log-b' })],
    });
    assert.equal(ok.state, 'success');
    assert.equal(ok.events.length, 2);

    const low = decideParsedState({
      events: [sampleEvent('purchase'), sampleEvent('sale', { voice_log_id: 'log-b', confidence: 0.7 })],
    });
    assert.equal(low.state, 'confirm_needed');
  });

  it('multi-intent missing_fields also breaks confidence', () => {
    const r = decideParsedState({
      events: [
        sampleEvent('expense'),
        sampleEvent('credit', { voice_log_id: 'log-c', missing_fields: ['party_name'] }),
      ],
    });
    assert.equal(r.state, 'confirm_needed');
    // 多条不触发 QA-36 单条判定
    assert.equal(r.unrecognized, false);
  });

  it('confidence threshold is 0.8 (regression guard)', () => {
    assert.equal(CONFIDENT_THRESHOLD, 0.8);
    // 0.8 边界值：多条全 0.8 仍 success
    const r = decideParsedState({
      events: [
        sampleEvent('purchase', { confidence: 0.8 }),
        sampleEvent('sale', { voice_log_id: 'b', confidence: 0.8 }),
      ],
    });
    assert.equal(r.state, 'success');
  });
});
