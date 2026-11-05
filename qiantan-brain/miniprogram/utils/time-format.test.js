const { describe, it } = require('node:test');
const assert = require('node:assert');
const T = require('./time-format');

describe('time-format', () => {
  it('treats ISO strings without timezone as UTC', () => {
    assert.equal(T.cstTime('2026-10-30T16:30:00'), '10-31 00:30');
  });

  it('handles explicit Z and offsets', () => {
    assert.equal(T.cstTime('2026-10-30T16:30:00Z'), '10-31 00:30');
    assert.equal(T.cstTime('2026-10-31T00:30:00+08:00'), '10-31 00:30');
  });

  it('crosses the day boundary in CST date', () => {
    assert.equal(T.cstDate('2026-10-30T16:30:00'), '2026-10-31');
    assert.equal(T.cstDate('2026-10-30T15:59:59'), '2026-10-30');
  });

  it('keeps date-only values on the same day', () => {
    assert.equal(T.cstDate('2026-10-30'), '2026-10-30');
  });

  it('falls back gracefully for empty or invalid values', () => {
    assert.equal(T.cstDate(''), '');
    assert.equal(T.cstDate(null), '');
    assert.equal(T.cstDate('not-a-date'), 'not-a-date');
  });
});
