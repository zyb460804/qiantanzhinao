"""QA 第三轮对抗测试修复回归（2026-10-04，Agent B 域：inventory/purchase/catalog）。

五个实测缺陷的本文件回归：

  1. X2 离线同步 sale 单价无上限：offline-sync 对 sale 事件校验
     unit_price ≤ 100万、total_amount（若有）≤ 100万（与语音/POS/商品目录
     售价同口径），违规逐条 failed（不整单 422、不落库、不写死信），
     合法 sale 与贴上限值照常入账。
  2. X7 SKU shelf_life_hours 负数落库：create/update 均要求 0~87600 的
     整数（catalog 语义 0=不限），负数/超上限/非整数 → 422
     「保质期必须为 0~87600 小时」；缺省回归默认 72。
  3. X10 SKU 改名撞同名 500：update_sku 改名撞
     uq_active_sku_name_per_merchant → 409「商品已存在」（对齐 create_sku）。
  4. X3 采购负成本双层放行：from-advice cost<0 → 422「采购单价不能为负」
     （不再静默回落品类默认价，合并路径同拦）；acceptance
     actual_unit_cost<0 → 422。
  5. X13 采购状态机跳步：draft 直接 acceptance → 409「请先确认采购单再
     登记到货」；正规顺序流 from-advice → confirm-order → acceptance →
     confirm 全链路 200 回归。

fixture / 幂等写法沿用 tests/test_qa_r2_fixes_b.py。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.models.batch import BatchLifecycle
from app.models.inventory import InventoryRecord
from app.models.purchase import PurchaseItem, PurchaseList


pytestmark = pytest.mark.asyncio

MID = uuid.UUID(TEST_MERCHANT_ID)

OFFLINE_URL = "/api/v1/inventory/offline-sync"
SKU_URL = "/api/v1/catalog/skus"


# ---------------------------------------------------------------------------
# 公共夹具（与 test_qa_r2_fixes_b.py 同款）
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
                batch_label=f"qa-r3b-{uuid.uuid4().hex[:8]}",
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


async def _make_confirmed_purchase_item(client, db_session, qty=20, cost=2.0) -> tuple[str, str]:
    """from-advice 建单 + confirm-order（X13 后 acceptance 要求 confirmed 及以后）。

    返回 (list_id, item_id)。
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


def _unique_name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


# ---------------------------------------------------------------------------
# 缺陷 1（X2）：离线同步 sale 单价/金额上限 —— 逐条 failed
# ---------------------------------------------------------------------------


class TestOfflineSyncSalePriceCap:
    async def test_sale_unit_price_1e13_failed_and_not_persisted(self, client, db_session):
        """X2 实测探针：sale unit_price=1e13 → 该条 failed（附原因），台账/批次不动。"""
        await _seed_stock(db_session, qty=50)
        key = "qa-r3b-huge-sale-price-001"
        payload = {
            "items": [
                _offline_item(key, "sale", quantity=1, unit_price=10000000000000),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["created"] == 0
        assert data["failed"] == 1
        assert data["results"][0]["status"] == "error"
        assert "销售单价超出上限" in data["results"][0]["message"]

        # 违规项绝不落库（台账不被污染，批次不误扣）
        assert await _records_for(db_session, key) == []
        assert [float(q) for q in await _batch_quantities(db_session)] == [50.0]

    async def test_sale_total_amount_over_cap_failed(self, client, db_session):
        """unit_price 合法但显式 total_amount 超上限 → 同样逐条 failed。"""
        await _seed_stock(db_session, qty=50)
        key = "qa-r3b-huge-sale-total-001"
        payload = {
            "items": [
                _offline_item(key, "sale", quantity=1, unit_price=2, total_amount=2000000),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["failed"] == 1
        assert "销售金额超出上限" in data["results"][0]["message"]
        assert await _records_for(db_session, key) == []
        assert [float(q) for q in await _batch_quantities(db_session)] == [50.0]

    async def test_mixed_batch_bad_sale_failed_good_created_and_idempotent(
        self, client, db_session
    ):
        """批处理语义：一坏一好同批 → 坏的 failed 给原因，好的照常 created；
        重放同批：好的变 duplicate 且 DB 恰 1 条（预拒绝项不写死信、不落库）。"""
        await _seed_stock(db_session, qty=50)
        bad_key, good_key = "qa-r3b-mix-bad-001", "qa-r3b-mix-good-001"
        payload = {
            "items": [
                _offline_item(bad_key, "sale", quantity=1, unit_price=10000000000000),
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

        retry = await client.post(OFFLINE_URL, json=payload)
        assert retry.status_code == 200, retry.text
        retry_data = retry.json()["data"]
        assert retry_data["duplicate"] == 1
        assert retry_data["failed"] == 1
        assert len(await _records_for(db_session, good_key)) == 1
        assert await _records_for(db_session, bad_key) == []
        # 合法 sale 只扣 1 斤批次（50 → 49）
        assert [float(q) for q in await _batch_quantities(db_session)] == [49.0]

    async def test_boundary_sale_price_still_created(self, client, db_session):
        """回归：普通售价照常入账；贴上限（恰 100 万）不误伤。"""
        await _seed_stock(db_session, qty=50)
        normal_key = "qa-r3b-normal-sale-001"
        boundary_key = "qa-r3b-boundary-sale-001"
        payload = {
            "items": [
                _offline_item(normal_key, "sale", quantity=2, unit_price=3.5),
                # 单价恰 100 万，total_amount 未传由服务端补算 1×100万 ≤ 上限
                _offline_item(boundary_key, "sale", quantity=1, unit_price=1000000),
            ]
        }
        resp = await client.post(OFFLINE_URL, json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["created"] == 2, data
        assert data["failed"] == 0
        assert len(await _records_for(db_session, normal_key)) == 1
        assert len(await _records_for(db_session, boundary_key)) == 1


# ---------------------------------------------------------------------------
# 缺陷 2（X7）：SKU shelf_life_hours 必须为 0~87600 的整数
# ---------------------------------------------------------------------------


class TestShelfLifeHoursValidation:
    async def test_create_negative_rejected_422(self, client):
        """X7 实测探针：create shelf_life_hours=-5 → 422，不落库。"""
        resp = await client.post(
            SKU_URL, json={"name": _unique_name("保质期负数"), "shelf_life_hours": -5}
        )
        assert resp.status_code == 422, resp.text
        assert "保质期必须为 0~87600 小时" in resp.json()["detail"]

    async def test_update_negative_and_over_max_rejected_422(self, client):
        """update 路径同拦：-5 与 87601（超上限）均 422，原值不被改写。"""
        created = await client.post(
            SKU_URL, json={"name": _unique_name("保质期更新"), "shelf_life_hours": 48}
        )
        assert created.status_code == 200, created.text
        sku_id = created.json()["data"]["sku_id"]

        for bad in (-5, 87601):
            resp = await client.put(f"{SKU_URL}/{sku_id}", json={"shelf_life_hours": bad})
            assert resp.status_code == 422, resp.text
            assert "保质期必须为 0~87600 小时" in resp.json()["detail"]

        listed = await client.get(SKU_URL)
        by_name = {s["name"]: s for s in listed.json()["data"]}
        row = next(s for s in by_name.values() if s["sku_id"] == sku_id)
        assert row["shelf_life_hours"] == 48

    async def test_zero_and_max_accepted_200(self, client):
        """边界放行：0=不限 与 87600（上限）均 200。"""
        for i, hours in enumerate((0, 87600)):
            resp = await client.post(
                SKU_URL,
                json={"name": _unique_name(f"保质期边界{i}"), "shelf_life_hours": hours},
            )
            assert resp.status_code == 200, resp.text

        listed = await client.get(SKU_URL)
        hours_values = {s["shelf_life_hours"] for s in listed.json()["data"]}
        assert {0, 87600} <= hours_values

    async def test_default_regression_72(self, client):
        """缺省回归：不传 shelf_life_hours → 沿用默认 72。"""
        resp = await client.post(SKU_URL, json={"name": _unique_name("保质期缺省")})
        assert resp.status_code == 200, resp.text
        listed = await client.get(SKU_URL)
        row = next(s for s in listed.json()["data"] if s["sku_id"] == resp.json()["data"]["sku_id"])
        assert row["shelf_life_hours"] == 72


# ---------------------------------------------------------------------------
# 缺陷 3（X10）：SKU 改名撞同名 → 409（非 500）
# ---------------------------------------------------------------------------


class TestSkuRenameConflict:
    async def test_rename_to_existing_active_name_409(self, client):
        """X10 实测探针：改成同商户另一活跃 SKU 的名字 → 409 商品已存在。"""
        name_a = _unique_name("撞名甲")
        name_b = _unique_name("撞名乙")
        first = await client.post(SKU_URL, json={"name": name_a})
        assert first.status_code == 200, first.text
        second = await client.post(SKU_URL, json={"name": name_b})
        assert second.status_code == 200, second.text
        sku_b = second.json()["data"]["sku_id"]

        resp = await client.put(f"{SKU_URL}/{sku_b}", json={"name": name_a})
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == "商品已存在"

        # 冲突后 B 的名字保持不变（rollback 生效，无半提交）
        listed = await client.get(SKU_URL)
        row_b = next(s for s in listed.json()["data"] if s["sku_id"] == sku_b)
        assert row_b["name"] == name_b

    async def test_rename_to_free_name_regression_200(self, client):
        """回归：改成未占用的名字照常 200。"""
        created = await client.post(SKU_URL, json={"name": _unique_name("改名前")})
        assert created.status_code == 200, created.text
        sku_id = created.json()["data"]["sku_id"]
        new_name = _unique_name("改名后")
        resp = await client.put(f"{SKU_URL}/{sku_id}", json={"name": new_name})
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["name"] == new_name


# ---------------------------------------------------------------------------
# 缺陷 4（X3）：采购负成本 —— 草稿与验收两处 422
# ---------------------------------------------------------------------------


class TestPurchaseNegativeCost:
    async def test_from_advice_negative_cost_422_no_silent_default(self, client, db_session):
        """X3 实测探针：cost=-10 → 422「采购单价不能为负」，不再回落默认价落草稿。"""
        resp = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 5, "cost": -10, "unit": "斤"}]},
        )
        assert resp.status_code == 422, resp.text
        assert "采购单价不能为负" in resp.json()["detail"]

        # 无静默回落：没有以品类默认价落任何采购项
        async with db_session() as session:
            items = (
                (await session.execute(select(PurchaseItem).where(PurchaseItem.merchant_id == MID)))
                .scalars()
                .all()
            )
            assert items == []

    async def test_from_advice_merge_path_negative_cost_422(self, client, db_session):
        """合并路径同拦：已建单后重提同名项 cost=-10 → 422，原行不被改写。"""
        _, item_id = await _make_confirmed_purchase_item(client, db_session, qty=5, cost=2.0)
        resp = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 3, "cost": -10, "unit": "斤"}]},
        )
        assert resp.status_code == 422, resp.text
        assert "采购单价不能为负" in resp.json()["detail"]

        async with db_session() as session:
            item = await session.get(PurchaseItem, uuid.UUID(item_id))
            assert float(item.actual_qty) == 5.0  # 原行数量未被合并
            assert float(item.actual_unit_cost) == 2.0

    async def test_acceptance_negative_actual_unit_cost_422(self, client, db_session):
        """验收 actual_unit_cost=-1 → 422，采购项验收字段不被污染。"""
        list_id, item_id = await _make_confirmed_purchase_item(client, db_session, qty=3, cost=2.0)
        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={
                "items": [
                    {
                        "item_id": item_id,
                        "arrival_qty": 3,
                        "accepted_qty": 3,
                        "actual_unit_cost": -1,
                    }
                ]
            },
        )
        assert res.status_code == 422, res.text

        async with db_session() as session:
            item = await session.get(PurchaseItem, uuid.UUID(item_id))
            assert float(item.actual_unit_cost) == 2.0  # 建单值未被改写
            assert item.accepted_qty is None


# ---------------------------------------------------------------------------
# 缺陷 5（X13）：采购状态机 —— draft 直接验收 409，正规顺序流回归
# ---------------------------------------------------------------------------


class TestPurchaseStateMachine:
    async def test_draft_direct_acceptance_409(self, client, db_session):
        """X13 实测探针：draft 不 confirm-order 直接验收 → 409，状态保持 draft。"""
        gen = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 5, "cost": 2.0, "unit": "斤"}]},
        )
        assert gen.status_code == 200, gen.text
        list_id = gen.json()["data"]["list_id"]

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

        res = await client.post(
            f"/api/v1/purchase/{list_id}/acceptance",
            json={"items": [{"item_id": str(item.id), "arrival_qty": 5, "accepted_qty": 5}]},
        )
        assert res.status_code == 409, res.text
        assert "请先确认采购单再登记到货" in res.json()["detail"]

        async with db_session() as session:
            plist = await session.get(PurchaseList, uuid.UUID(list_id))
            assert plist.status == "draft"  # 未被跳步改写
            assert plist.accepted_at is None

    async def test_canonical_flow_from_advice_to_confirm_regression(self, client, db_session):
        """正规顺序流回归：from-advice → confirm-order → acceptance → confirm 全 200，
        批次/库存/清单状态全链路正确。"""
        gen = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 20, "cost": 2.0, "unit": "斤"}]},
        )
        assert gen.status_code == 200, gen.text
        list_id = gen.json()["data"]["list_id"]

        # ① 确认下单：draft → confirmed
        conf = await client.post(f"/api/v1/purchase/{list_id}/confirm-order", json={})
        assert conf.status_code == 200, conf.text
        assert conf.json()["data"]["status"] == "confirmed"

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
        item_id = str(item.id)

        # ② 登记到货：confirmed → accepted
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
        assert acc.json()["data"]["status"] == "accepted"

        # ③ 确认入库：accepted → stored
        confirm = await client.post(f"/api/v1/purchase/{list_id}/acceptance/confirm", json={})
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["confirmed_count"] == 1

        async with db_session() as session:
            plist = await session.get(PurchaseList, uuid.UUID(list_id))
            assert plist.status == "stored"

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
