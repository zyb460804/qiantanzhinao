"""顾客扫码自助点单端到端测试：菜单 → 待确认单 → 摊主确认/拒绝 → 收款。

断言全部走 HTTP 接口（/inventory/current、/pos/orders 列表等真实口径），
不直接拼 ORM 查询；覆盖：
- 菜单免登录可读、无成本字段外露、无售价商品不下发、无效码 404/40401；
- 顾客下单幂等（client_request_id 重放）、售罄 409（40902）、未确认不可收款；
- 摊主确认：扣批次库存（FIFO，库存 10→8）、落 source=customer 台账（订单列表
  source=customer）、转 pending 走既有 /pay 收款；库存被并发生意吃掉后确认 409；
- 摊主拒绝：cancelled 释放预占、库存不动；
- 点单码查询/轮换（旧码立即失效）。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from tests.conftest import TEST_MERCHANT_ID


OTHER_MERCHANT_ID = "00000000-0000-0000-0000-000000000002"

from app.core.timezone import utc_now
from app.models.catalog import ProductSKU
from app.models.inventory import InventoryRecord
from app.services.batch import create_batch


async def _seed_stock(db_session, quantity: Decimal = Decimal("10")):
    """白菜（product 1）入库 + 商户自有 SKU 售价 3.5（菜单/下单价格口径）。

    采购写两条账：InventoryRecord（ledger，菜单数据源）+ BatchLifecycle
    （批次，FIFO 预占/扣减口径）——与真实采购链路一致。
    """
    async with db_session() as session:
        await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            "白菜-customer-test",
            quantity,
            unit_cost=Decimal("2"),
        )
        session.add(
            ProductSKU(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                name="白菜",
                canonical_unit="斤",
                default_sale_price=Decimal("3.5"),
                is_active=True,
            )
        )
        session.add(
            InventoryRecord(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                product_id=1,
                sku_id=None,
                quantity=quantity,
                unit="斤",
                unit_cost=Decimal("2"),
                total_amount=quantity * Decimal("2"),
                event_type="purchase",
                event_time=utc_now(),
                source="purchase",
            )
        )
        await session.commit()


async def _stall_code(client) -> str:
    resp = await client.get("/api/v1/pos/customer-stall-code")
    assert resp.status_code == 200
    return resp.json()["data"]["code"]


def _order_payload(request_id: str, quantity: float = 2.0):
    return {
        "client_request_id": request_id,
        "items": [{"product_id": 1, "quantity": quantity}],
    }


async def _stock_of(client, product_id: int) -> float:
    """经 /inventory/current 读当日可售量（与菜单同数据源）。"""
    resp = await client.get("/api/v1/inventory/current")
    assert resp.status_code == 200
    for item in resp.json()["data"]:
        if item["product_id"] == product_id:
            return float(item["current_qty"])
    return 0.0


async def _server_orders(client) -> list[dict]:
    resp = await client.get("/api/v1/pos/orders?limit=100")
    assert resp.status_code == 200
    return resp.json()["data"]


@pytest.mark.asyncio
async def test_pos_orders_meta_total_present(client, db_session):
    """BUG-035 回归：GET /pos/orders 须返回 meta.total（int，>=0），

    前端据此渲染「共 N 笔 / 仅显示前 L 笔」，避免 limit 封顶时静默截断。
    """
    await _seed_stock(db_session)
    resp = await client.get("/api/v1/pos/orders?limit=100")
    assert resp.status_code == 200
    body = resp.json()
    meta = body.get("meta") or {}
    assert "total" in meta, "meta.total 缺失：前端无法感知订单总数"
    assert isinstance(meta["total"], int) and meta["total"] >= 0
    assert len(body.get("data") or []) <= meta["total"]



@pytest.mark.asyncio
async def test_menu_returns_sellable_items_without_cost_fields(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    resp = await client.get(f"/api/v1/customer/{code}/menu")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["stall_name"] == "测试摊位"
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["name"] == "白菜"
    assert item["price"] == 3.5
    assert item["unit"] == "斤"
    assert item["stock_qty"] == 10.0
    # 红线：顾客侧响应绝不携带成本字段
    assert "avg_cost" not in item
    assert "unit_cost" not in item
    assert item.get("original_price") is None  # 无特价活动


@pytest.mark.asyncio
async def test_menu_invalid_code_returns_40401(client):
    resp = await client.get("/api/v1/customer/nope0000000/menu")
    assert resp.status_code == 404
    assert resp.json()["code"] == 40401


@pytest.mark.asyncio
async def test_menu_hides_zero_stock_products(client, db_session):
    await _seed_stock(db_session, quantity=Decimal("0"))
    code = await _stall_code(client)
    resp = await client.get(f"/api/v1/customer/{code}/menu")
    assert resp.status_code == 200
    assert resp.json()["data"]["items"] == []


@pytest.mark.asyncio
async def test_create_pending_confirm_order_is_idempotent(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    first = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-0001")
    )
    assert first.status_code == 200
    data = first.json()["data"]
    assert data["status"] == "pending_confirm"
    assert data["total_amount"] == 7.0  # 2 斤 × 3.5，服务端定价
    # 幂等重放：同 client_request_id 返回既有单
    retry = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-0001")
    )
    assert retry.status_code == 200
    assert retry.json()["data"]["duplicate"] is True
    # 全库只有这一张单，且 source=customer、预占不扣库存
    orders = await _server_orders(client)
    assert len(orders) == 1
    assert orders[0]["source"] == "customer"
    assert orders[0]["status"] == "pending_confirm"
    assert await _stock_of(client, 1) == 10.0


@pytest.mark.asyncio
async def test_create_order_sold_out_returns_40902(client, db_session):
    await _seed_stock(db_session, quantity=Decimal("1"))
    code = await _stall_code(client)
    resp = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-soldout", quantity=5.0)
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == 40902


@pytest.mark.asyncio
async def test_pay_blocked_before_confirm(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-payblk")
    )
    order_id = created.json()["data"]["order_id"]
    resp = await client.post(
        f"/api/v1/pos/orders/{order_id}/pay", json={"amount": 7.0, "method": "cash"}
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_confirm_consumes_stock_then_pay_succeeds(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-confirm")
    )
    order_id = created.json()["data"]["order_id"]

    confirmed = await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["data"]["status"] == "pending"

    # 确认才扣库存：FIFO 批次 10 → 8
    assert await _stock_of(client, 1) == 8.0
    # 订单转 pending、source=customer（台账口径走 /inventory/history 验证）
    history = await client.get("/api/v1/inventory/history?limit=50")
    sale_rows = [r for r in history.json()["data"] if r.get("event_type") == "sale"]
    assert any(r.get("source") == "customer" and float(r.get("total_amount") or 0) == 7.0
               for r in sale_rows)

    # 确认后沿用既有收款流程
    paid = await client.post(
        f"/api/v1/pos/orders/{order_id}/pay", json={"amount": 7.0, "method": "cash"}
    )
    assert paid.status_code == 200
    assert paid.json()["data"]["status"] == "paid"


@pytest.mark.asyncio
async def test_confirm_insufficient_stock_returns_409_and_rolls_back(client, db_session):
    await _seed_stock(db_session, quantity=Decimal("5"))
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-race", quantity=5.0)
    )
    order_id = created.json()["data"]["order_id"]
    # 下单后库存被并发生意吃掉（摊主线下卖掉 4 斤）
    await client.post(
        "/api/v1/pos/orders",
        json={
            "client_id": "pos-race-consume-01",
            "payment_method": "cash",
            "items": [{"product_id": 1, "quantity": 4, "unit": "斤", "unit_price": 3.5}],
        },
    )
    resp = await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
    assert resp.status_code == 409
    assert resp.json()["code"] == 40902
    # 确认失败：订单保持待确认、库存不被半扣（只剩并发生意扣的 4）
    orders = {o["order_id"]: o for o in await _server_orders(client)}
    assert orders[order_id]["status"] == "pending_confirm"
    assert await _stock_of(client, 1) == 1.0


@pytest.mark.asyncio
async def test_reject_releases_pending_order(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-reject")
    )
    order_id = created.json()["data"]["order_id"]
    rejected = await client.post(f"/api/v1/pos/orders/{order_id}/customer-reject")
    assert rejected.status_code == 200
    assert rejected.json()["data"]["status"] == "cancelled"
    # 拒绝释放预占：库存不动、订单 cancelled
    assert await _stock_of(client, 1) == 10.0
    orders = {o["order_id"]: o for o in await _server_orders(client)}
    assert orders[order_id]["status"] == "cancelled"
    # 拒绝后再确认是 409 状态冲突
    again = await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_customer_order_status_endpoint(client, db_session):
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-status")
    )
    order_id = created.json()["data"]["order_id"]
    status = await client.get(f"/api/v1/customer/{code}/orders/{order_id}")
    assert status.status_code == 200
    assert status.json()["data"]["status_label"] == "待摊主确认"
    # 跨商户隔离：另一摊位的码查不到本摊订单（X-Test-Merchant-Id 自动建第二个商户）
    other = await client.get(
        "/api/v1/pos/customer-stall-code", headers={"X-Test-Merchant-Id": OTHER_MERCHANT_ID}
    )
    other_code = other.json()["data"]["code"]
    cross = await client.get(f"/api/v1/customer/{other_code}/orders/{order_id}")
    assert cross.status_code == 404


@pytest.mark.asyncio
async def test_stall_code_rotate_deactivates_old(client, db_session):
    old = await _stall_code(client)
    resp = await client.post("/api/v1/pos/customer-stall-code/reset", json={})
    assert resp.status_code == 200
    new = resp.json()["data"]["code"]
    assert new != old
    # 旧码菜单 404、新码菜单 200
    old_menu = await client.get(f"/api/v1/customer/{old}/menu")
    assert old_menu.status_code == 404
    new_menu = await client.get(f"/api/v1/customer/{new}/menu")
    assert new_menu.status_code == 200


@pytest.mark.asyncio
async def test_customer_pending_list_and_route_ordering(client, db_session):
    """摊主端待确认列表（2026-11-04 路由遮蔽回归）。

    /pos/orders/customer-pending 是字面量段，若在 pos.py /orders/{order_id}
    动态段之后注册会被抢匹配 422（"customer-pending" 被当 UUID 解析）——
    本用例命中该路由即固化 include 顺序约束。
    """
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-pending")
    )
    order_id = created.json()["data"]["order_id"]

    resp = await client.get("/api/v1/pos/orders/customer-pending")
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert isinstance(rows, list)
    mine = [r for r in rows if r["order_id"] == order_id]
    assert len(mine) == 1
    row = mine[0]
    assert row["total_amount"] == 7.0
    assert row["item_count"] == 1
    assert row["items"][0]["product_name"] == "白菜"
    assert row["items"][0]["quantity"] == 2.0

    # 确认后从待确认列表消失
    await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
    after = await client.get("/api/v1/pos/orders/customer-pending")
    assert after.status_code == 200
    assert all(r["order_id"] != order_id for r in after.json()["data"])


@pytest.mark.asyncio
async def test_customer_pending_list_isolated_per_merchant(client, db_session):
    """跨商户隔离：另一摊位的待确认列表不含本摊订单。"""
    await _seed_stock(db_session)
    code = await _stall_code(client)
    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-isolation")
    )
    order_id = created.json()["data"]["order_id"]
    other = await client.get(
        "/api/v1/pos/orders/customer-pending",
        headers={"X-Test-Merchant-Id": OTHER_MERCHANT_ID},
    )
    assert other.status_code == 200
    assert all(r["order_id"] != order_id for r in other.json()["data"])


@pytest.mark.asyncio
async def test_menu_stock_matches_order_check(client, db_session):
    """菜单 stock_qty 与下单校验同口径（2026-11-04 批次口径统一回归）。

    菜单此前用库存流水口径、下单用批次口径，出现「菜单有余量、下单售罄」
    漂移。现菜单 stock_qty 取批次可用量：预占不扣（下单后不变），确认才扣
    （10 → 8 与 _available_quantity / FIFO 消耗一致）。
    """
    await _seed_stock(db_session)
    code = await _stall_code(client)
    menu = await client.get(f"/api/v1/customer/{code}/menu")
    assert menu.json()["data"]["items"][0]["stock_qty"] == 10.0

    created = await client.post(
        f"/api/v1/customer/{code}/orders", json=_order_payload("cust-req-samesrc")
    )
    order_id = created.json()["data"]["order_id"]
    menu = await client.get(f"/api/v1/customer/{code}/menu")
    assert menu.json()["data"]["items"][0]["stock_qty"] == 10.0  # 预占不扣

    await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
    menu = await client.get(f"/api/v1/customer/{code}/menu")
    assert menu.json()["data"]["items"][0]["stock_qty"] == 8.0  # 确认才扣，批次口径
