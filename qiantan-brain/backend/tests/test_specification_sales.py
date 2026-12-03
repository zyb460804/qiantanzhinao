"""V6 规格收银端到端回归：ProductSpecification 接入销售链路。

覆盖 POS 规格计价（默认价 + delta、显式价优先）、规格注入防护（跨 SKU/
停用/伪造 spec_id）、批量规格端点、语音规格映射与补价重算、
product-ranking 规格细分（spec_stats：销量/销售额/占比）。

断言全部走 HTTP 响应与订单详情回查（/pos/orders/{id} 已回显规格），
不经 ORM 直查断言。全部 SQL 走 SQLAlchemy 参数绑定，测试内无手工拼 SQL。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.models.catalog import ProductSpecification, ProductSKU
from app.services.batch import create_batch


async def _seed_sku_with_spec(db_session, *, sku_name="测试番茄", delta=0.50):
    """建带规格的 SKU + 批次库存（品类 product_id=1 白菜 conftest 已播种）。"""
    async with db_session() as session:
        sku = ProductSKU(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=sku_name,
            canonical_unit="斤",
            default_sale_price=5.00,
            is_active=True,
        )
        session.add(sku)
        await session.flush()
        spec = ProductSpecification(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            sku_id=sku.id,
            name="精品",
            price_delta=delta,
            is_active=True,
        )
        session.add(spec)
        batch_label = "spec-" + uuid.uuid4().hex[:8]
        await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            batch_label,
            Decimal("20"),
            unit_cost=Decimal("2.00"),
        )
        await session.commit()
        return sku.id, spec.id


def _order_payload(client_id, sku_id, spec_id=None, qty=2, price=None):
    """下单 payload（items 单行 dict，与 test_pos_api.py 同款风格）。"""
    item = {"product_id": 1, "sku_id": sku_id, "specification_id": spec_id, "quantity": qty, "unit": "斤"}
    if price is not None:
        item["unit_price"] = price
    return {"client_id": client_id, "payment_method": "cash", "items": [item]}


async def _order_item_detail(client, order_id):
    """订单详情回查：返回 items 明细（含规格回显）。"""
    resp = await client.get("/api/v1/pos/orders/" + str(order_id))
    assert resp.status_code == 200
    return resp.json()["data"]["items"]


@pytest.mark.asyncio
async def test_pos_order_with_spec_prices_default_plus_delta(client, db_session):
    """规格下单：未显式报价 → 默认价 5.00 + delta 0.50 = 5.50，行落规格。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    payload = _order_payload("spec-e2e-001", str(sku_id), str(spec_id), qty=2)
    resp = await client.post("/api/v1/pos/orders", json=payload)
    assert resp.status_code == 200, resp.text
    order_id = resp.json()["data"]["order_id"]
    assert resp.json()["data"]["total_amount"] == 11.0  # 2 × 5.50
    items = await _order_item_detail(client, order_id)
    assert len(items) == 1
    assert items[0]["specification_id"] == str(spec_id)
    assert items[0]["specification_name"] == "精品"
    assert items[0]["unit_price"] == 5.5
    assert items[0]["total_amount"] == 11.0


@pytest.mark.asyncio
async def test_pos_explicit_price_wins_over_spec_delta(client, db_session):
    """显式价优先：摊主口中已是成交价，规格不叠加（防双重计价）。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    payload = _order_payload("spec-e2e-002", str(sku_id), str(spec_id), qty=1, price=6.0)
    resp = await client.post("/api/v1/pos/orders", json=payload)
    assert resp.status_code == 200
    order_id = resp.json()["data"]["order_id"]
    assert resp.json()["data"]["total_amount"] == 6.0
    items = await _order_item_detail(client, order_id)
    assert items[0]["unit_price"] == 6.0
    assert items[0]["specification_id"] == str(spec_id)


@pytest.mark.asyncio
async def test_pos_rejects_spec_from_another_sku(client, db_session):
    """跨 SKU 规格注入：规格 A 挂到 SKU B 的行上 → 400。"""
    async with db_session() as session:
        sku_a = ProductSKU(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name="注入甲",
            canonical_unit="斤",
            default_sale_price=5.00,
            is_active=True,
        )
        sku_b = ProductSKU(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name="注入乙",
            canonical_unit="斤",
            default_sale_price=9.00,
            is_active=True,
        )
        session.add_all([sku_a, sku_b])
        await session.flush()
        spec = ProductSpecification(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            sku_id=sku_a.id,
            name="大果",
            price_delta=1.00,
            is_active=True,
        )
        session.add(spec)
        batch_label = "spec-x-" + uuid.uuid4().hex[:8]
        await create_batch(
            session,
            uuid.UUID(TEST_MERCHANT_ID),
            1,
            "白菜",
            batch_label,
            Decimal("20"),
        )
        await session.commit()
        spec_id, sku_b_id = spec.id, sku_b.id

    payload = _order_payload("spec-e2e-003", str(sku_b_id), str(spec_id), qty=1)
    resp = await client.post("/api/v1/pos/orders", json=payload)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_pos_rejects_unknown_or_inactive_spec(client, db_session):
    """停用/伪造 spec_id → 400，不静默按标准价下单。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    async with db_session() as session:
        spec = await session.get(ProductSpecification, spec_id)
        spec.is_active = False
        await session.commit()

    payload = _order_payload("spec-e2e-004", str(sku_id), str(spec_id), qty=1)
    resp = await client.post("/api/v1/pos/orders", json=payload)
    assert resp.status_code == 400

    payload2 = _order_payload("spec-e2e-005", str(sku_id), str(uuid.uuid4()), qty=1)
    resp2 = await client.post("/api/v1/pos/orders", json=payload2)
    assert resp2.status_code == 400


@pytest.mark.asyncio
async def test_catalog_specs_batch_endpoint(client, db_session):
    """GET /catalog/specs 批量返回活跃规格；非法 id 跳过。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    ids_param = ",".join([str(sku_id), str(uuid.uuid4()), "not-a-uuid"])
    resp = await client.get("/api/v1/catalog/specs", params={"sku_ids": ids_param})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert str(sku_id) in data
    specs = data[str(sku_id)]
    assert len(specs) == 1
    assert specs[0]["spec_id"] == str(spec_id)
    assert specs[0]["name"] == "精品"
    assert specs[0]["price_delta"] == 0.5


@pytest.mark.asyncio
async def test_voice_parse_maps_spec_and_recomputes_amount(client, db_session):
    """语音「精品测试番茄两斤」→ sale 事件映射规格 + 缺价按默认价+delta 补价重算。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    resp = await client.post("/api/v1/voice/parse-text", json={"text": "卖精品测试番茄两斤"})
    assert resp.status_code == 200, resp.text
    events = resp.json()["data"]["events"]
    assert events, "应解析出 sale 事件"
    sale = next(e for e in events if e["event_type"] == "sale")
    assert sale.get("specification", {}).get("spec_id") == str(spec_id)
    assert sale["specification"]["name"] == "精品"
    # 缺价补价：默认价 5.00 + 0.50，数量 2 → 金额 11.0
    assert sale["unit_price"] == 5.5
    assert sale["total_amount"] == 11.0
    # 补价后不再提示缺金额
    assert "amount" not in (sale.get("missing_fields") or [])


@pytest.mark.asyncio
async def test_product_ranking_returns_spec_stats(client, db_session):
    """product-ranking 主排行口径不变，附规格细分（销量/销售额/占比）。"""
    sku_id, spec_id = await _seed_sku_with_spec(db_session)
    payload = _order_payload("spec-e2e-rank-1", str(sku_id), str(spec_id), qty=2)
    resp = await client.post("/api/v1/pos/orders", json=payload)
    assert resp.status_code == 200
    # 第二笔走标准价（无规格）
    payload2 = _order_payload("spec-e2e-rank-2", str(sku_id), None, qty=1, price=5.0)
    resp2 = await client.post("/api/v1/pos/orders", json=payload2)
    assert resp2.status_code == 200

    ranking = await client.get("/api/v1/reports/product-ranking", params={"days": 7})
    assert ranking.status_code == 200
    rows = ranking.json()["data"]
    row = next(r for r in rows if r["product_id"] == 1)
    # 主排行口径不变：POS 3 斤 × (5.50 + 5.00) = 16.0
    assert row["sale_revenue"] == 16.0
    stats = {s["spec_name"]: s for s in row["spec_stats"]}
    assert set(stats) == {"精品", "标准价"}
    assert stats["精品"]["sale_revenue"] == 11.0
    assert stats["精品"]["sale_qty"] == 2.0
    assert stats["精品"]["share_pct"] == 68.8  # 11 / 16
    assert stats["标准价"]["sale_revenue"] == 5.0
    assert stats["标准价"]["share_pct"] == 31.2
