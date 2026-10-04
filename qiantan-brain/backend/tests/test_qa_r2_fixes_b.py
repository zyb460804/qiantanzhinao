"""QA 第二轮对抗测试修复回归（2026-10-03，Agent B 域：inventory/purchase）。

三个实测缺陷的本文件回归：

  1. N3 离线同步接受负数量销售：offline-sync 对 sale/purchase 显式传入的
     quantity 校验 > 0，违规项按接口既有逐条结果模式计入 failed（results
     给原因），不整单 422、不落库 —— 负数量不再被符号归一静默翻转方向。
  2. N4 离线同步接受天价进价：offline-sync 的 purchase 类 item 套用与
     from-advice / PUT /item 相同的三重上限（数量≤10万、单价≤100万、
     单项总额≤100万），超限逐条 failed，不落流水/批次。
  3. N5 验收单价无上限：acceptance 对每个验收项校验 accepted_qty≤10万
     （0=合法缺货放行）、actual_unit_cost≤100万、单项总额≤100万，超限
     422（文案与 from-advice 同源）；合法验收/入库全链路不回归。

幂等回归沿用 tests/test_offline_sync.py / test_qa_fixes_p.py 的写法：
同 key 重放 duplicate、DB 层恰 1 条；供应商全链路对齐
test_purchase_acceptance.py 的 fixture 风格。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.models.accounts import SupplierPayable
from app.models.batch import BatchLifecycle
from app.models.catalog import Supplier
from app.models.inventory import InventoryRecord
from app.models.purchase import PurchaseItem, PurchaseList


pytestmark = pytest.mark.asyncio

MID = uuid.UUID(TEST_MERCHANT_ID)

OFFLINE_URL = "/api/v1/inventory/offline-sync"


# ---------------------------------------------------------------------------
# 公共夹具
# ---------------------------------------------------------------------------


async def _seed_stock(db_session, product_id=1, qty=50, unit_cost="1.0", sku_id=None):
    """落一笔采购流水 + 对应批次，给 offline sale 提供可扣库存。"""
    async with db_session() as session:
        now = datetime.utcnow()
        session.add(
            InventoryRecord(
                merchant_id=MID,
                product_id=product_id,
                sku_id=sku_id,
                quantity=Decimal(str(qty)),
                unit="斤",
                unit_cost=Decimal(unit_cost),
                total_amount=Decimal(str(qty)) * Decimal(unit_cost),
                event_type="purchase",
                event_time=now,
            )
        )
        session.add(
            BatchLifecycle(
                merchant_id=MID,
                product_id=product_id,
                sku_id=sku_id,
                batch_label=f"qa-r2b-{uuid.uuid4().hex[:8]}",
                purchase_date=now,
                purchase_qty=Decimal(str(qty)),
                remaining_qty=Decimal(str(qty)),
                expiry_date=now + timedelta(hours=72),
                status="sellable",
                unit_cost=Decimal(unit_cost),
            )
        )
        await session.commit()


async def _records_for(db_session, key: str) -> list[InventoryRecord]:
    async with db_session() as session:
        rows = (
            (
                await session.execute(
                    select(InventoryRecord).where(InventoryRecord.idempotency_key == key)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def _batch_quantities(db_session) -> list[Decimal]:
    async with db_session() as session:
        rows = (
            (await session.execute(select(BatchLifecycle).where(BatchLifecycle.merchant_id == MID)))
            .scalars()
            .all()
        )
        return [b.remaining_qty for b in rows]


async def _make_purchase_item(client, db_session, qty=20, cost=2.0) -> tuple[str, str]:
    """from-advice 建单（单条手动项）+ confirm-order，返回 (list_id, item_id)。

    QA R3（X13 2026-10-04）：acceptance 加状态前置校验后，draft 直接验收
    409 —— 本 helper 统一补 confirm-order 步骤，走正规顺序流。
    """
    gen = await client.post(
        "/api/v1/purchase/from-advice",
        json={"items": [{"name": "白菜", "qty": qty, "cost": cost, "unit": "斤"}]},
    )
    assert gen.status_code == 200, gen.text
    list_id = gen.json()["data"]["list_id"]
    conf = await client.post(f"/api/v1/purchase/{list_id}/confirm-order", json={})
    assert conf.status_code == 200, conf.text
    async with db_session() as session:
        item = (
            (
                await session.execute(
                    select(PurchaseItem).where(PurchaseItem.list_id == uuid.UUID(list_id))
                )
            )
            .scalars()
            .first()
        )
    assert item is not None
    return list_id, str(item.id)


def _offline_item(key, event_type, **extra) -> dict:
    item = {
        "idempotency_key": key,
        "event_type": event_type,
        "product_id": 1,
        "unit": "斤",
        "source": "offline",
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
# 缺陷 1（N3）：离线同步拒绝负数量销售 —— 逐条 failed，不整单 422
# ---------------------------------------------------------------------------


class TestOfflineSyncNegativeQuantity:
    async def test_negative_sale_item_failed_and_not_persisted(self, client, db_session):
        """N3 实测探针：sale quantity=-8 → 该条 failed（附原因），库存/批次不动。"""
        await _seed_stock(db_session, qty=50)
        key = "qa-r2b-neg-sale-001"
        payload = {
            "items": [
                _offline_item(key, "sale", quantity=-8, unit_price=2),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["created"] == 0
        assert data["failed"] == 1
        assert data["results"][0]["status"] == "error"
        assert "数量" in data["results"][0]["message"]

        # 违规项绝不落库（库存不虚增，批次不误扣）
        assert await _records_for(db_session, key) == []
        assert [float(q) for q in await _batch_quantities(db_session)] == [50.0]

    async def test_negative_purchase_item_failed_too(self, client, db_session):
        """sale/purchase 同规则：purchase quantity=-5 同样逐条 failed。"""
        key = "qa-r2b-neg-purchase-001"
        payload = {
            "items": [
                _offline_item(key, "purchase", quantity=-5, unit_cost=2.0),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["failed"] == 1
        assert data["results"][0]["status"] == "error"
        assert await _records_for(db_session, key) == []
        assert await _batch_quantities(db_session) == []

    async def test_mixed_batch_bad_item_fails_good_item_still_created(self, client, db_session):
        """批处理语义：一坏一好同批 → 坏的 failed 给原因，好的照常 created。

        重放同批：好的变 duplicate 且 DB 恰 1 条（幂等回归），坏的仍 failed
        （不落库、不产生死信重放绕过通道）。
        """
        await _seed_stock(db_session, qty=50)
        bad_key, good_key = "qa-r2b-mix-bad-001", "qa-r2b-mix-good-001"
        payload = {
            "items": [
                _offline_item(bad_key, "sale", quantity=-8, unit_price=2),
                _offline_item(good_key, "sale", quantity=1, unit_price=2),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["created"] == 1
        assert data["failed"] == 1
        by_key = {r["idempotency_key"]: r for r in data["results"]}
        assert by_key[bad_key]["status"] == "error"
        assert by_key[good_key]["status"] == "created"
        assert await _records_for(db_session, bad_key) == []
        assert len(await _records_for(db_session, good_key)) == 1

        # 同 key 重放幂等：created → duplicate，仍恰 1 条；坏的保持拒绝
        retry = await client.post(OFFLINE_URL, json=payload)
        assert retry.status_code == 200, retry.text
        retry_data = retry.json()["data"]
        assert retry_data["duplicate"] == 1
        assert retry_data["failed"] == 1
        assert len(await _records_for(db_session, good_key)) == 1
        assert await _records_for(db_session, bad_key) == []

        # 正常 sale quantity=1 只扣 1 斤批次（50 → 49）
        assert [float(q) for q in await _batch_quantities(db_session)] == [49.0]


# ---------------------------------------------------------------------------
# 缺陷 2（N4）：离线同步 purchase 类三重上限 —— 逐条 failed
# ---------------------------------------------------------------------------


class TestOfflineSyncPurchaseCaps:
    async def test_purchase_unit_cost_1e12_rejected(self, client, db_session):
        """N4 实测探针：purchase unit_cost=1e12 → 逐条 failed，不落流水/批次。"""
        key = "qa-r2b-huge-cost-001"
        payload = {
            "items": [
                _offline_item(key, "purchase", quantity=1, unit_cost=1000000000000),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["failed"] == 1
        assert data["results"][0]["status"] == "error"
        assert "采购单价超出上限" in data["results"][0]["message"]
        assert await _records_for(db_session, key) == []
        assert await _batch_quantities(db_session) == []

    async def test_purchase_qty_over_cap_rejected(self, client, db_session):
        """数量上限同口径：qty=100001（>10万）→ failed。"""
        key = "qa-r2b-huge-qty-001"
        payload = {
            "items": [
                _offline_item(key, "purchase", quantity=100001, unit_cost=1.0),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["failed"] == 1
        assert "采购数量超出上限" in data["results"][0]["message"]
        assert await _records_for(db_session, key) == []

    async def test_purchase_line_total_over_cap_rejected(self, client, db_session):
        """单价合法但单项总额超限：1000 × 5000 = 500万 → failed。"""
        key = "qa-r2b-huge-total-001"
        payload = {
            "items": [
                _offline_item(key, "purchase", quantity=1000, unit_cost=5000),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["failed"] == 1
        assert "采购金额超出上限" in data["results"][0]["message"]
        assert await _records_for(db_session, key) == []

    async def test_normal_and_boundary_purchase_still_created(self, client, db_session):
        """回归：正常采购照常入账；贴上限（总额恰 100 万）不误伤。"""
        normal_key = "qa-r2b-normal-purchase-001"
        boundary_key = "qa-r2b-boundary-purchase-001"
        payload = {
            "items": [
                _offline_item(normal_key, "purchase", quantity=10, unit_cost=2.0),
                _offline_item(boundary_key, "purchase", quantity=100000, unit_cost=10),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["created"] == 2, data
        assert data["failed"] == 0
        assert len(await _records_for(db_session, normal_key)) == 1
        assert len(await _records_for(db_session, boundary_key)) == 1
        # 批次随采购建立：10 + 100000
        assert sorted(float(q) for q in await _batch_quantities(db_session)) == [
            10.0,
            100000.0,
        ]


# ---------------------------------------------------------------------------
# 缺陷 3（N5）：验收数量/单价/单项总额上限 —— 超限 422
# ---------------------------------------------------------------------------


class TestAcceptanceAmountCaps:
    async def test_acceptance_rejects_unit_cost_1e9(self, client, db_session):
        """N5 实测探针：actual_unit_cost=1e9 → 422，采购项字段不被污染。"""
        list_id, item_id = await _make_purchase_item(client, db_session, qty=3, cost=2.0)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 3,
                        "accepted_qty": 3,
                        "actual_unit_cost": 1000000000,
                    }
                ]
            },
        )
        assert res.status_code == 422, res.text
        assert "采购单价超出上限" in res.json()["detail"]

        async with db_session() as session:
            item = await session.get(PurchaseItem, uuid.UUID(item_id))
            # 验收数据未写入（单价保持建单值，accepted_qty 仍为空）
            assert float(item.actual_unit_cost) == 2.0
            assert item.accepted_qty is None

    async def test_acceptance_rejects_accepted_qty_over_cap(self, client, db_session):
        """accepted_qty=100001（>10万）→ 422 采购数量超出上限。

        from-advice / PUT /item 已在更早环节拦同上限（无法经由 API 造出
        qty>10万 的采购项），故直接种库构造越界存量行，单测 acceptance 自身。
        """
        async with db_session() as session:
            # X13：acceptance 现要求 confirmed 及以后，直接种 confirmed 单。
            plist = PurchaseList(merchant_id=MID, status="confirmed")
            session.add(plist)
            await session.flush()
            item = PurchaseItem(
                list_id=plist.id,
                merchant_id=MID,
                product_id=1,
                recommended_qty=Decimal("100001"),
                actual_qty=Decimal("100001"),
                unit="斤",
                estimated_unit_cost=Decimal("1.0"),
                status="pending",
            )
            session.add(item)
            await session.commit()
            list_id, item_id = str(plist.id), str(item.id)

        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={"items": [{"item_id": item_id, "arrival_qty": 100001, "accepted_qty": 100001}]},
        )
        assert res.status_code == 422, res.text
        assert "采购数量超出上限" in res.json()["detail"]

    async def test_acceptance_rejects_line_total_over_cap(self, client, db_session):
        """单价合法但单项总额超限：1000 × 5000 = 500万 → 422 采购金额超出上限。"""
        list_id, item_id = await _make_purchase_item(client, db_session, qty=1000, cost=2.0)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 1000,
                        "accepted_qty": 1000,
                        "actual_unit_cost": 5000,
                    }
                ]
            },
        )
        assert res.status_code == 422, res.text
        assert "采购金额超出上限" in res.json()["detail"]

    async def test_zero_accepted_qty_is_still_legal_shortage(self, client, db_session):
        """accepted_qty=0 合法缺货回归：验收 200，confirm 不入库。"""
        list_id, item_id = await _make_purchase_item(client, db_session, qty=10, cost=2.0)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={"items": [{"item_id": item_id, "arrival_qty": 0, "accepted_qty": 0}]},
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["status"] == "accepted"

        confirm = await client.post(f"/api/v1/purchase/{list_id}/acceptance/confirm", json={})
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["confirmed_count"] == 0

        async with db_session() as session:
            records = (
                (
                    await session.execute(
                        select(InventoryRecord).where(
                            InventoryRecord.merchant_id == MID,
                            InventoryRecord.source == "purchase_list",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert records == []

    async def test_acceptance_boundary_values_pass(self, client, db_session):
        """贴上限不误伤：accepted_qty=100000 × cost=10（总额恰 100 万）→ 200。"""
        list_id, item_id = await _make_purchase_item(client, db_session, qty=100000, cost=10)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 100000,
                        "accepted_qty": 100000,
                        "actual_unit_cost": 10,
                    }
                ]
            },
        )
        assert res.status_code == 200, res.text

    async def test_acceptance_normal_flow_regression(self, client, db_session):
        """正常验收 200 回归（对齐 test_purchase_acceptance 既有语义）。"""
        list_id, item_id = await _make_purchase_item(client, db_session, qty=20, cost=2.0)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 20,
                        "accepted_qty": 18,
                        "shortage_qty": 2,
                        "actual_unit_cost": 2.5,
                        "quality_ok": True,
                    }
                ],
                "notes": "正常验收，缺2斤",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["status"] == "accepted"
        assert data["items_processed"] == 1
        assert data["total_accepted_qty"] == 18.0


# ---------------------------------------------------------------------------
# ③ 供应商（vendor）建单 → 绑定 → 验收 → 入库 全链路正常回归
# ---------------------------------------------------------------------------


class TestVendorFullChain:
    async def test_supplier_order_acceptance_store_chain(self, client, db_session):
        """建单 → 绑供应商 → 验收 → 入库：库存/批次/应付全链路正常。"""
        async with db_session() as session:
            supplier = Supplier(merchant_id=MID, name=f"链路供应商-{uuid.uuid4().hex[:6]}")
            session.add(supplier)
            await session.commit()
            supplier_id = supplier.id

        list_id, item_id = await _make_purchase_item(client, db_session, qty=20, cost=2.0)

        bind = await client.put(
            f"/api/v1/purchase/item/{item_id}", json={"supplier_id": str(supplier_id)}
        )
        assert bind.status_code == 200, bind.text

        acc = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 20,
                        "accepted_qty": 18,
                        "shortage_qty": 2,
                        "actual_unit_cost": 2.5,
                        "quality_ok": True,
                    }
                ]
            },
        )
        assert acc.status_code == 200, acc.text

        confirm = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance/confirm", json={"notes": "确认入库"}
        )
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["confirmed_count"] == 1

        async with db_session() as session:
            record = (
                (
                    await session.execute(
                        select(InventoryRecord).where(
                            InventoryRecord.merchant_id == MID,
                            InventoryRecord.source == "purchase_list",
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert float(record.quantity) == 18.0
            assert float(record.unit_cost) == 2.5

            batch = (
                (
                    await session.execute(
                        select(BatchLifecycle).where(BatchLifecycle.merchant_id == MID)
                    )
                )
                .scalars()
                .one()
            )
            assert float(batch.remaining_qty) == 18.0

            payable = (
                (
                    await session.execute(
                        select(SupplierPayable).where(
                            SupplierPayable.supplier_id == supplier_id,
                            SupplierPayable.direction == "purchase",
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert float(payable.amount) == 45.0  # 18 × 2.5

            plist = await session.get(PurchaseList, uuid.UUID(list_id))
            assert plist.status == "stored"
