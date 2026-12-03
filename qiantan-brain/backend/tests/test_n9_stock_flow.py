"""N9-F3 商品进销存流水报表回归测试。

覆盖：参数校验、空库响应结构、四流恒等式、撤销流水排除、租户隔离。
"""
import uuid
from datetime import date
from decimal import Decimal

from app.core.timezone import cst_day_bounds_utc
from app.models.inventory import InventoryRecord


MERCHANT = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_MERCHANT = uuid.UUID("00000000-0000-0000-0000-000000000999")
URL = "/api/v1/reports/stock-flow"


def _record(merchant_id, product_id, quantity, event_type, when, voided=False):
    return InventoryRecord(
        merchant_id=merchant_id,
        product_id=product_id,
        quantity=Decimal(str(quantity)),
        unit="斤",
        event_type=event_type,
        event_time=when,
        is_voided=voided,
    )


async def test_stock_flow_validates_parameters(client):
    base = {"start": "2026-01-01", "end": "2026-01-02"}
    cases = [
        {},
        {"start": "2026-01-02", "end": "2026-01-01"},
        {"start": "2020-01-01", "end": "2026-01-01"},
        {**base, "page": 0},
        {**base, "limit": 101},
        {"start": "not-a-date", "end": "2026-01-02"},
    ]
    for params in cases:
        res = await client.get(URL, params=params)
        assert res.status_code == 422


async def test_stock_flow_empty_structure(client):
    res = await client.get(URL, params={"start": "2026-01-01", "end": "2026-01-03"})
    assert res.status_code == 200
    data = res.json()["data"]
    for key in ("start", "end", "page", "limit", "total", "items", "equation"):
        assert key in data
    assert data["start"] == "2026-01-01" and data["end"] == "2026-01-03"
    assert data["total"] == 0 and data["items"] == []
    assert "期初" in data["equation"]


async def test_stock_flow_balance_equation(client, db_session):
    prior = cst_day_bounds_utc(date(2026, 1, 1))[0]
    inside = cst_day_bounds_utc(date(2026, 1, 2))[0]
    async with db_session() as session:
        session.add_all(
            [
                _record(MERCHANT, 1, 10, "purchase", prior),
                _record(MERCHANT, 1, 5, "purchase", inside),
                _record(MERCHANT, 1, -3, "sale", inside),
                _record(MERCHANT, 1, -1, "waste", inside),
            ]
        )
        await session.commit()

    res = await client.get(URL, params={"start": "2026-01-02", "end": "2026-01-02"})
    assert res.status_code == 200
    items = res.json()["data"]["items"]
    assert len(items) == 1
    row = items[0]
    assert row["product_id"] == 1
    assert row["product_name"] == "白菜"
    assert row["opening_qty"] == 10.0
    assert row["purchase_qty"] == 5.0
    assert row["sale_out_qty"] == 3.0
    assert row["waste_out_qty"] == 1.0
    assert row["closing_qty"] == 11.0
    assert row["balance_check"] == 0.0
    assert (
        row["opening_qty"]
        + row["purchase_qty"]
        + row["signed_sale_qty"]
        + row["signed_waste_qty"]
        + row["other_adjust_qty"]
        == row["closing_qty"]
    )


async def test_stock_flow_excludes_voided_and_other_merchant(client, db_session):
    inside = cst_day_bounds_utc(date(2026, 1, 2))[0]
    async with db_session() as session:
        session.add_all(
            [
                _record(MERCHANT, 2, 7, "purchase", inside),
                _record(MERCHANT, 2, 99, "purchase", inside, voided=True),
                _record(OTHER_MERCHANT, 3, 50, "purchase", inside),
            ]
        )
        await session.commit()

    res = await client.get(URL, params={"start": "2026-01-02", "end": "2026-01-02"})
    assert res.status_code == 200
    items = res.json()["data"]["items"]
    ids = {row["product_id"] for row in items}
    assert 2 in ids
    assert 3 not in ids, "其它商户的流水不得出现在报表中"
    row = next(r for r in items if r["product_id"] == 2)
    assert row["purchase_qty"] == 7.0, "已撤销流水不得计入"
    assert row["closing_qty"] == 7.0
    assert row["balance_check"] == 0.0
