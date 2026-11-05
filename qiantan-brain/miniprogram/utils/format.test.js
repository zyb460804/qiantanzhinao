const { describe, it } = require('node:test');
const assert = require('node:assert');
const fmt = require('./format');

describe('money formatting', () => {
  it('formats thousands separators and two decimals', () => {
    assert.equal(fmt.money(1234.5), '1,234.50');
    assert.equal(fmt.money(-1234.5), '-1,234.50');
  });

  it('handles floating point boundary like 1.005', () => {
    assert.equal(fmt.money(1.005), '1.01');
  });

  it('renders 0.00 for empty or non-finite numbers', () => {
    assert.equal(fmt.money(null), '0.00');
    assert.equal(fmt.money(''), '0.00');
    assert.equal(fmt.money(NaN), '0.00');
    assert.equal(fmt.money(Infinity), '0.00');
  });

  it('keeps non-numeric strings visible for debugging bad data', () => {
    assert.equal(fmt.money('abc'), 'abc');
  });
});

describe('abnormal price', () => {
  it('flags >=10000 or >=1000x cost', () => {
    assert.equal(fmt.isAbnormalPrice(10000, 1), true);
    assert.equal(fmt.isAbnormalPrice(1001, 1), true);
    assert.equal(fmt.isAbnormalPrice(999, 1), false);
    assert.equal(fmt.isAbnormalPrice(50, 0), false);
  });
});
