"""熟客集点卡集成测试 — 收款累点 / 集满抵扣 / 雷达与推送回流。

覆盖：
- 默认规则回显与 PUT 更新（越界 400）
- 收款成功自动累点（按实付取整、赊账不累、重试幂等）
- deduct_points 事务内扣点 + 应收重算（含金额上下限衔接）
- 未集满拒绝抵扣 / 赊账单拒绝抵扣
- regulars 响应并入 points
- push 评估产出 loyalty_ready 事件（走既有频控）

查询一律走 ORM 表达式（参数绑定由 SQLAlchemy 承担）；断言用的客户名
收敛为模块常量，避免测试里散落魔法字符串。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.models.loyalty import LoyaltyEvent, LoyaltyLedger
from app.services.batch import create_batch


CUSTOMER = "老陈"
CUSTOMER_MISSING = "从没来过"


async def _seed_stock(db_session, quantity: int = 10):
    async with db_session() as session:
        await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            f"白菜-loyalty-{uuid.uuid4().hex[:6]}",
            Decimal(str(quantity)),
            unit_cost=Decimal("1.00"),
        )
        await session.commit()


def _order_payload(client_id: str, **overrides):
    payload = {
        "client_id": client_id,
        "payment_method": "cash",
        "customer_name": CUSTOMER,
        "items": [{"product_id": 1, "quantity": 2, "unit": "斤", "unit_price": 5.0}],
    }
    payload.update(overrides)
    return payload


async def _get_ledger(session) -> LoyaltyLedger | None:
    return (
        await session.execute(
            select(LoyaltyLedger).where(LoyaltyLedger.customer_name == CUSTOMER)
        )
    ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_settings_roundtrip_and_bounds(client):
    got = await client.get("/api/v1/loyalty/settings")
    assert got.status_code == 200
    assert got.json()["data"]["enabled"] is True
    assert got.json()["data"]["spend_per_point"] == 10

    bad = await client.put("/api/v1/loyalty/settings", json={"spend_per_point": 0})
    assert bad.status_code == 400

    ok = await client.put(
        "/api/v1/loyalty/settings",
        json={"spend_per_point": 5, "points_per_yuan": 5, "threshold": 20, "enabled": True},
    )
    assert ok.status_code == 200
    data = ok.json()["data"]
    assert (data["spend_per_point"], data["points_per_yuan"], data["threshold"]) == (5, 5, 20)


@pytest.mark.asyncio
async def test_paid_order_earns_points_and_replay_is_idempotent(client, db_session):
    await _seed_stock(db_session)
    payload = _order_payload("loyalty-earn-001")
    first = await client.post("/api/v1/pos/orders", json=payload)
    assert first.status_code == 200
    # 实付 10 元 / 每满 10 元 1 点 → +1 点
    assert first.json()["data"]["loyalty"] == {"earned": 1, "points": 1}
    # 同 client_id 幂等重放：原单已 earn，重放走既有回查分支，不重复累点
    retry = await client.post("/api/v1/pos/orders", json=payload)
    assert retry.status_code == 200
    assert retry.json()["data"]["duplicate"] is True

    async with db_session() as session:
        ledger = await _get_ledger(session)
        assert ledger is not None and ledger.points == 1
        earn_events = (
            await session.execute(
                select(LoyaltyEvent).where(LoyaltyEvent.kind == "earn")
            )
        ).scalars().all()
        assert len(earn_events) == 1 and earn_events[0].delta == 1


@pytest.mark.asyncio
async def test_credit_order_does_not_earn_and_rejects_deduct(client, db_session):
    await _seed_stock(db_session)
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload("loyalty-credit-001", payment_method="credit", deduct_points=True),
    )
    # schema 层直接拒绝：赊账订单不支持用点抵扣
    assert resp.status_code == 422
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload("loyalty-credit-002", payment_method="credit"),
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "credit"
    assert "loyalty" not in resp.json()["data"]
    async with db_session() as session:
        assert await _get_ledger(session) is None


@pytest.mark.asyncio
async def test_deduct_points_recalculates_total_and_deducts_ledger(client, db_session):
    # 两单攒点各买 10 斤 + 抵扣单买 5 斤 → 种足 60 斤库存
    await _seed_stock(db_session, quantity=60)
    # 先攒点：两单实付各 100 元 → 10 + 10 = 20 点（默认每 10 元 1 点）
    for i in range(2):
        resp = await client.post(
            "/api/v1/pos/orders",
            json=_order_payload(
                f"loyalty-acc-{i}",
                items=[{"product_id": 1, "quantity": 10, "unit": "斤", "unit_price": 10.0}],
            ),
        )
        assert resp.status_code == 200
    async with db_session() as session:
        ledger = await _get_ledger(session)
        assert ledger is not None and ledger.points == 20

    # 集满抵扣：阈值调到 20 → 解锁一次性立减；商品额 25 元，抵扣 floor(20/10)=2 元
    # → 应收 23；收款后再累 floor(23/10)=2 点
    put = await client.put("/api/v1/loyalty/settings", json={"threshold": 20})
    assert put.status_code == 200
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload(
            "loyalty-redeem-001",
            items=[{"product_id": 1, "quantity": 5, "unit": "斤", "unit_price": 5.0}],
            deduct_points=True,
        ),
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total_amount"] == 23.0
    assert data["loyalty"]["redeemed_points"] == 20
    assert data["loyalty"]["points_discount"] == 2.0
    # points 恒为最终余额：先抵扣后累点 → 20 - 20 + 2 = 2
    assert data["loyalty"]["points"] == 2
    assert data["loyalty"]["earned"] == 2

    async with db_session() as session:
        ledger = await _get_ledger(session)
        assert ledger is not None and ledger.points == 2  # 20 - 20 抵扣 + 2 本单累点
        redeem_events = (
            await session.execute(
                select(LoyaltyEvent).where(LoyaltyEvent.kind == "redeem")
            )
        ).scalars().all()
        assert len(redeem_events) == 1 and redeem_events[0].delta == -20


@pytest.mark.asyncio
async def test_deduct_rejected_before_threshold(client, db_session):
    await _seed_stock(db_session)
    # 只有 1 单 10 元 → 1 点，未满 50 阈值
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload("loyalty-acc-single"),
    )
    assert resp.status_code == 200
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload("loyalty-redeem-blocked", deduct_points=True),
    )
    assert resp.status_code == 409
    assert "集点未满" in resp.json()["detail"]
    # 抵扣被拒 → 整单不入账（异常回滚），余额保持 1 点
    async with db_session() as session:
        ledger = await _get_ledger(session)
        assert ledger is not None and ledger.points == 1


@pytest.mark.asyncio
async def test_regulars_merge_points_and_push_ready_event(client, db_session):
    await _seed_stock(db_session, quantity=20)
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload(
            "loyalty-merge-001",
            items=[{"product_id": 1, "quantity": 10, "unit": "斤", "unit_price": 10.0}],
        ),
    )
    assert resp.status_code == 200

    regulars = await client.get("/api/v1/ops/customers/regulars")
    assert regulars.status_code == 200
    entry = next(e for e in regulars.json()["data"] if e["customer_name"] == CUSTOMER)
    assert entry["points"] == 10

    # 10 点未满默认阈值 50 → push 评估不应产出熟客集满事件
    pushed = await client.post("/api/v1/push/evaluate")
    assert pushed.status_code == 200
    assert not any(
        e["key"].startswith("loyalty_ready:") for e in pushed.json()["data"]["events"]
    )

    # 阈值调到 10 → 集满事件出现（走既有 24h 去重 / 单日 2 条频控）
    await client.put("/api/v1/loyalty/settings", json={"threshold": 10})
    pushed = await client.post("/api/v1/push/evaluate")
    assert pushed.status_code == 200
    keys = [e["key"] for e in pushed.json()["data"]["events"]]
    assert f"loyalty_ready:{CUSTOMER}" in keys


@pytest.mark.asyncio
async def test_loyalty_ranking_and_detail(client, db_session):
    await _seed_stock(db_session)
    resp = await client.post(
        "/api/v1/pos/orders",
        json=_order_payload(
            "loyalty-rank-001",
            items=[{"product_id": 1, "quantity": 6, "unit": "斤", "unit_price": 10.0}],
        ),
    )
    assert resp.status_code == 200

    ranking = await client.get("/api/v1/loyalty")
    assert ranking.status_code == 200
    rows = ranking.json()["data"]
    assert len(rows) == 1
    assert rows[0]["customer_name"] == CUSTOMER and rows[0]["points"] == 6

    detail = await client.get("/api/v1/loyalty/" + CUSTOMER)
    assert detail.status_code == 200
    data = detail.json()["data"]
    assert data["points"] == 6
    assert data["ready"] is False
    assert len(data["events"]) == 1 and data["events"][0]["kind"] == "earn"

    missing = await client.get("/api/v1/loyalty/" + CUSTOMER_MISSING)
    assert missing.status_code == 200
    assert missing.json()["data"]["points"] == 0
