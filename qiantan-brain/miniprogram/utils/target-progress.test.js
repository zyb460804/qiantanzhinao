const { describe, it } = require('node:test');
const assert = require('node:assert');
const target = require('./target-progress');

describe('daily target progress', () => {
  it('returns empty state when no target', () => {
    const p = target.build(0, 520);
    assert.equal(p.dailyTargetPct, 0);
    assert.equal(p.dailyTargetBarPct, 0);
    assert.equal(p.dailyTargetAchieved, false);
    assert.equal(p.dailyTargetRemainText, '0.00');
  });

  it('computes progress and remaining amount', () => {
    const p = target.build(800, 500);
    assert.equal(p.dailyTargetText, '800.00');
    assert.equal(p.dailyTargetPct, 63);
    assert.equal(p.dailyTargetBarPct, 63);
    assert.equal(p.dailyTargetRemainText, '300.00');
    assert.equal(p.dailyTargetAchieved, false);
  });

  it('caps the bar at 100 and marks achieved', () => {
    const p = target.build(800, 1000);
    assert.equal(p.dailyTargetPct, 125);
    assert.equal(p.dailyTargetBarPct, 100);
    assert.equal(p.dailyTargetRemainText, '0.00');
    assert.equal(p.dailyTargetAchieved, true);
  });

  it('never shows negative percent on refund-heavy day', () => {
    const p = target.build(800, -50);
    assert.equal(p.dailyTargetPct, 0);
    assert.equal(p.dailyTargetBarPct, 0);
    assert.equal(p.dailyTargetRemainText, '850.00');
  });

  it('formats thousands separators', () => {
    const p = target.build(12000, 6000);
    assert.equal(p.dailyTargetText, '12,000.00');
    assert.equal(p.dailyTargetPct, 50);
  });
});
