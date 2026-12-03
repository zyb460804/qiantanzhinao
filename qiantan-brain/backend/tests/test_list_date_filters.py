"""记录列表页日期/关键词筛选 — /pos/orders、/ops/waste、/expenses/invoices、/reconciliation/tasks。

配套前端记录页「查旧账」能力（2026-10-04）：
- 日期区间按 CST 业务日口径：created_at/event_time 为 naive UTC，经
  cst_day_bounds_utc 换算成 UTC 窗口；Date 列（invoice_date、task.date）直接比较。
- /pos/orders 客户名 contains 匹配，LIKE 通配符 %/_ 按字面量转义。
- start > end 一律 400 中文报错。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today
from app.models.payment import ReconciliationTask
from app.services.batch import create_batch


async def _seed_stock(db_session, quantity: int = 10):
    async with db_session() as session:
        await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            f"白菜-flt-{uuid.uuid4().hex[:6]}",
            Decimal(str(quantity)),
        )
        await session.commit()


def _order_payload(client_id: str, **overrides):
    payload = {
        "client_id": client_id,
        "payment_method": "cash",
        "customer_name": "王大姐",
        "items": [{"product_id": 1, "quantity": 2, "unit": "斤", "unit_price": 3.5}],
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_pos_orders_filter_by_customer_name(client, db_session):
    await _seed_stock(db_session)
    r1 = await client.post("/api/v1/pos/orders", json=_order_payload("flt-cust-1"))
    r2 = await client.post(
        "/api/v1/pos/orders", json=_order_payload("flt-cust-2", customer_name="李二")
    )
    assert r1.status_code == 200 and r2.status_code == 200

    listed = (await client.get("/api/v1/pos/orders?customer_name=王大")).json()["data"]
    assert [o["customer_name"] for o in listed] == ["王大姐"]

    # LIKE 通配符按字面量匹配：「王%」不命中「王大姐」
    listed = (await client.get("/api/v1/pos/orders?customer_name=王%")).json()["data"]
    assert listed == []


@pytest.mark.asyncio
async def test_pos_orders_filter_by_date_range(client, db_session):
    await _seed_stock(db_session)
    created = await client.post("/api/v1/pos/orders", json=_order_payload("flt-date-1"))
    assert created.status_code == 200

    today = cst_today()
    in_range = (
        await client.get(f"/api/v1/pos/orders?start={today}&end={today}")
    ).json()["data"]
    assert len(in_range) == 1

    tomorrow = today + timedelta(days=1)
    out_range = (
        await client.get(f"/api/v1/pos/orders?start={tomorrow}&end={tomorrow}")
    ).json()["data"]
    assert out_range == []

    bad = await client.get(f"/api/v1/pos/orders?start={tomorrow}&end={today}")
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_ops_waste_filter_by_date_range(client, db_session):
    await _seed_stock(db_session)
    made = await client.post(
        "/api/v1/ops/waste",
        json={"product_id": 1, "quantity": 1, "unit": "斤", "reason": "腐烂", "notes": "筛选测试"},
    )
    assert made.status_code == 200

    today = cst_today()
    in_range = (
        await client.get(f"/api/v1/ops/waste?start={today}&end={today}")
    ).json()["data"]
    assert len(in_range) == 1

    tomorrow = today + timedelta(days=1)
    out_range = (
        await client.get(f"/api/v1/ops/waste?start={tomorrow}&end={tomorrow}")
    ).json()["data"]
    assert out_range == []

    bad = await client.get(f"/api/v1/ops/waste?start={tomorrow}&end={today}")
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_expenses_invoices_filter_by_date_range(client, db_session):
    today = cst_today()
    old = today - timedelta(days=40)
    r1 = await client.post(
        "/api/v1/expenses/invoices",
        json={
            "invoice_number": "FLT-001",
            "supplier_name": "甲供应商",
            "amount": 100,
            "invoice_date": today.isoformat(),
        },
    )
    r2 = await client.post(
        "/api/v1/expenses/invoices",
        json={
            "invoice_number": "FLT-002",
            "supplier_name": "乙供应商",
            "amount": 50,
            "invoice_date": old.isoformat(),
        },
    )
    assert r1.status_code == 200 and r2.status_code == 200

    in_range = (
        await client.get(f"/api/v1/expenses/invoices?start={today}&end={today}")
    ).json()["data"]
    assert [i["invoice_number"] for i in in_range] == ["FLT-001"]

    both = (await client.get("/api/v1/expenses/invoices")).json()["data"]
    assert {i["invoice_number"] for i in both} == {"FLT-001", "FLT-002"}

    tomorrow = today + timedelta(days=1)
    bad = await client.get(f"/api/v1/expenses/invoices?start={tomorrow}&end={today}")
    assert bad.status_code == 400
    # limit 越界（<1 / >200）→ 422
    assert (await client.get("/api/v1/expenses/invoices?limit=0")).status_code == 422
    assert (await client.get("/api/v1/expenses/invoices?limit=999")).status_code == 422


@pytest.mark.asyncio
async def test_reconciliation_tasks_filter_by_date_range(client, db_session):
    today = cst_today()
    yesterday = today - timedelta(days=1)
    async with db_session() as session:
        session.add_all(
            [
                ReconciliationTask(
                    merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                    channel="wechat",
                    date=today,
                    status="balanced",
                    system_total=Decimal("100"),
                    channel_total=Decimal("100"),
                    diff_amount=Decimal("0"),
                    fee_amount=Decimal("0"),
                    matched_count=1,
                ),
                ReconciliationTask(
                    merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                    channel="wechat",
                    date=yesterday,
                    status="exception",
                    system_total=Decimal("50"),
                    channel_total=Decimal("45"),
                    diff_amount=Decimal("5"),
                    fee_amount=Decimal("0"),
                    unmatched_system=1,
                ),
            ]
        )
        await session.commit()

    in_range = (
        await client.get(f"/api/v1/reconciliation/tasks?start={today}&end={today}")
    ).json()["data"]
    assert [t["date"] for t in in_range] == [today.isoformat()]

    both = (await client.get("/api/v1/reconciliation/tasks")).json()["data"]
    assert len(both) == 2

    bad = await client.get(f"/api/v1/reconciliation/tasks?start={today}&end={yesterday}")
    assert bad.status_code == 400
