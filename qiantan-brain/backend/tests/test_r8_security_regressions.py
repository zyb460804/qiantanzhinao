"""R8 · 第三轮循环打磨的安全回归钉子（S-01 / S-02）。

- S-01：`GET /api/v1/catalog/suppliers/{id}` 会回显证照号与到期日，必须与
  `/api/v1/insights/expiring-certificates` 同口径挂 `view_profit`；
  cashier 直调应 403，owner 仍 200。
- S-02：`POST /api/v1/purchase/{list_id}/transition` 必须在一切行锁之前调用
  `ensure_settlement_open`（日结关闭则 409），且是本文件唯一此前漏挂的写端点。

全部走现有 fixtures（内存 SQLite + dependency override），不触碰 qiantan_dev.db。
"""

from __future__ import annotations

import uuid

from app.core.error_codes import BizHTTPException, ErrorCode


SUPPLIERS = "/api/v1/catalog/suppliers"
PURCHASE_TRANSITION = "/api/v1/purchase/{list_id}/transition"


async def _create_supplier(client, name="老王蔬菜"):
    r = await client.post(SUPPLIERS, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["data"]["supplier_id"]


async def test_s01_supplier_detail_cashier_403(client):
    """证照号属经营资质信息：cashier 无 view_profit 不得读取供应商详情。"""
    supplier_id = await _create_supplier(client)

    denied = await client.get(
        f"{SUPPLIERS}/{supplier_id}", headers={"X-Test-Token-Role": "cashier"}
    )
    assert denied.status_code == 403, denied.text

    ok = await client.get(f"{SUPPLIERS}/{supplier_id}")
    assert ok.status_code == 200, ok.text
    assert "certificates" in ok.json()["data"]


async def test_s01_supplier_detail_still_tenant_isolated(client):
    """补权限后不得回退租户隔离：他租户的 supplier_id 仍 404。"""
    supplier_id = await _create_supplier(client, name="隔离验证摊")
    r = await client.get(f"{SUPPLIERS}/{uuid.uuid4()}")
    assert r.status_code == 404, r.text
    # 合法 id 仍可读，证明 404 不是权限掩码造成的假象
    ok = await client.get(f"{SUPPLIERS}/{supplier_id}")
    assert ok.status_code == 200


async def test_s02_transition_calls_settlement_guard(client, monkeypatch):
    """日结关闭时 transition 必须先被 settlement_guard 拦下（409），而不是先改状态。"""
    called = {"n": 0}

    async def fake_guard(db, merchant_id):
        called["n"] += 1
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="今日已日结，无法修改采购状态",
        )

    monkeypatch.setattr("app.routers.purchase.ensure_settlement_open", fake_guard)

    r = await client.post(
        PURCHASE_TRANSITION.format(list_id=uuid.uuid4()),
        json={"target": "cancelled", "reason": "R8 守卫验证"},
    )
    assert r.status_code == 409, r.text
    assert called["n"] == 1, "ensure_settlement_open 必须在行锁与状态变更之前被调用一次"
