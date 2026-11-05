const { describe, it } = require('node:test');
const assert = require('node:assert');
const Permissions = require('./permissions');

// 与 backend/app/models/staff.py ROLE_PERMISSIONS 保持一致（2026-10 口径）
const ROLES = {
  owner: [
    'view_profit', 'change_price', 'purchase_confirm', 'supplier_payment', 'credit_sale',
    'order_refund', 'inventory_adjust', 'record_waste', 'daily_settle', 'void_record',
    'export_data', 'manage_staff', 'batch_lock', 'batch_destroy',
  ],
  manager: [
    'view_profit', 'change_price', 'purchase_confirm', 'supplier_payment', 'credit_sale',
    'order_refund', 'inventory_adjust', 'record_waste', 'daily_settle', 'export_data',
  ],
  cashier: ['credit_sale', 'order_refund'],
  purchaser: ['purchase_confirm'],
  stocker: ['inventory_adjust', 'record_waste'],
  market_admin: ['batch_lock', 'batch_destroy', 'export_data'],
};

function can(page, role) {
  return Permissions.can(page, ROLES[role]);
}

describe('page permissions matrix', () => {
  it('owner passes every mapped page', () => {
    ['dashboard', 'report', 'finance', 'purchase', 'stocktake', 'staff', 'trace', 'catalog'].forEach((p) => {
      assert.equal(can(p, 'owner'), true, p);
    });
  });

  it('cashier only gets POS / credit / preorders', () => {
    assert.equal(can('pos', 'cashier'), true);
    assert.equal(can('credit', 'cashier'), true);
    assert.equal(can('preorders', 'cashier'), true);
    assert.equal(can('ops', 'cashier'), false);
    assert.equal(can('finance', 'cashier'), false);
    assert.equal(can('purchase', 'cashier'), false);
    assert.equal(can('stocktake', 'cashier'), false);
    assert.equal(can('report', 'cashier'), false);
    assert.equal(can('staff', 'cashier'), false);
  });

  it('purchaser gets purchase but not supplier management', () => {
    assert.equal(can('purchase', 'purchaser'), true);
    assert.equal(can('supplier', 'purchaser'), false);
    assert.equal(can('stocktake', 'purchaser'), false);
  });

  it('stocker gets stocktake / catalog / waste, not finance', () => {
    assert.equal(can('stocktake', 'stocker'), true);
    assert.equal(can('catalog', 'stocker'), true);
    assert.equal(can('ops', 'stocker'), true);
    assert.equal(can('finance', 'stocker'), false);
    assert.equal(can('report', 'stocker'), false);
  });

  it('manager gets profit pages but not staff/trace', () => {
    assert.equal(can('report', 'manager'), true);
    assert.equal(can('finance', 'manager'), true);
    assert.equal(can('supplier', 'manager'), true);
    assert.equal(can('staff', 'manager'), false);
    assert.equal(can('trace', 'manager'), false);
  });

  it('unmapped pages stay available to all staff', () => {
    ['promo', 'vision', 'devices'].forEach((p) => {
      assert.equal(can(p, 'cashier'), true, p);
      assert.equal(can(p, 'purchaser'), true, p);
    });
  });
});
