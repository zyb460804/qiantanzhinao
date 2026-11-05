const { describe, it } = require('node:test');
const assert = require('node:assert');
const gate = require('./permission-gate');

describe('permission gate', () => {
  it('owner always passes', () => {
    assert.equal(gate.allowed('purchase_confirm', false, () => false), true);
  });

  it('staff passes when holding the required permission', () => {
    assert.equal(gate.allowed('purchase_confirm', true, (p) => p === 'purchase_confirm'), true);
  });

  it('staff fails without the required permission', () => {
    assert.equal(gate.allowed('purchase_confirm', true, () => false), false);
  });

  it('supports any-of permission lists', () => {
    const has = (p) => p === 'batch_destroy';
    assert.equal(gate.allowed(['batch_lock', 'batch_destroy'], true, has), true);
    assert.equal(gate.allowed(['batch_lock', 'batch_destroy'], true, () => false), false);
  });
});
