"""Insights 一键改价（POST /pricing-suggestions/apply）回归测试。

覆盖产品审计 Top3 断链修复：定价建议 → 改 SKU 售价 → 推电子价签 → 落审计。
- apply 成功：价格更新 + PriceDisplay 落行/被同步 + PriceHistory/AuditLog 落审计
- 越权：无 change_price 权限的员工（cashier）→ 403（X-Staff-Id 注入角色）
- 跨商户 sku_id → 404；价格越界 / 缺字段 → 422；无 token → 401
- 幂等：同价重复 apply 返回幂等标记，不重复推价签、不重复写审计
- sync_price_display 批量化后行为回归（选择性同步/跨商户跳过/重复同步 upsert）
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.models.audit import AuditLog
from app.models.catalog import PriceHistory, ProductSKU
from app.models.device import PriceDisplay
from app.models.staff import StaffMember


OTHER_MERCHANT_ID = "00000000-0000-0000-0000-000000000002"


async def _seed_sku(
    db_session,
    merchant_id: str = TEST_MERCHANT_ID,
    name: str = "一键改价白菜",
    price: Decimal = Decimal("3.00"),
) -> uuid.UUID:
    """Seed 一个带售价的 SKU，返回其 id。"""
    mid = uuid.UUID(merchant_id)
    async with db_session() as session:
        sku = ProductSKU(
            merchant_id=mid,
            name=name,
            canonical_unit="斤",
            shelf_life_hours=72,
            category_group="叶菜类",
            default_sale_price=price,
        )
        session.add(sku)
        await session.commit()
        await session.refresh(sku)
        return sku.id


async def _create_staff(db_session, role: str = "cashier") -> str:
    async with db_session() as session:
        s = StaffMember(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=f"员工-{role}",
            role=role,
            is_active=True,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


class TestApplyPricingSuggestion:
    async def test_apply_requires_auth(self, auth_client):
        """无 token → 401。"""
        res = await auth_client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(uuid.uuid4()), "new_price": 2.5},
        )
        assert res.status_code == 401

    async def test_apply_updates_price_and_syncs_display(self, client, db_session):
        """apply 成功：售价更新 + 价签同步落行 + 双审计落库。"""
        sku_id = await _seed_sku(db_session, price=Decimal("3.00"))

        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(sku_id), "new_price": 2.5},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["old_price"] == 3.0
        assert data["new_price"] == 2.5
        assert data["product_name"] == "一键改价白菜"
        assert data["idempotent"] is False
        assert data["price_display_sync"]["synced"] == 1

        async with db_session() as session:
            sku = await session.get(ProductSKU, sku_id)
            assert sku.default_sale_price == Decimal("2.50")

            display = (
                await session.execute(select(PriceDisplay).where(PriceDisplay.sku_id == sku_id))
            ).scalar_one()
            assert display.current_price == Decimal("2.50")
            assert display.sync_status == "synced"
            assert display.price_source == "ai_discount"

            history = (
                await session.execute(select(PriceHistory).where(PriceHistory.sku_id == sku_id))
            ).scalar_one()
            assert history.old_price == Decimal("3.00")
            assert history.new_price == Decimal("2.50")
            assert history.reason == "ai_discount"

            audit = (
                await session.execute(select(AuditLog).where(AuditLog.target_id == str(sku_id)))
            ).scalar_one()
            assert audit.action == "edit"
            assert audit.target_table == "product_skus"

    async def test_cashier_without_change_price_forbidden(self, client, db_session):
        """cashier 无 change_price 权限 → 403，价格不变。"""
        sku_id = await _seed_sku(db_session, price=Decimal("3.00"))
        sid = await _create_staff(db_session, "cashier")

        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(sku_id), "new_price": 2.5},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403
        assert res.json()["detail"]

        async with db_session() as session:
            sku = await session.get(ProductSKU, sku_id)
            assert sku.default_sale_price == Decimal("3.00")
            displays = (
                await session.execute(select(PriceDisplay).where(PriceDisplay.sku_id == sku_id))
            ).scalars()
            assert displays.first() is None

    async def test_manager_with_change_price_allowed(self, client, db_session):
        """manager 有 change_price 权限 → 改价成功且 changed_by 记录员工名。"""
        sku_id = await _seed_sku(db_session, name="经理改价土豆", price=Decimal("4.00"))
        sid = await _create_staff(db_session, "manager")

        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(sku_id), "new_price": 3.6},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 200, res.text

        async with db_session() as session:
            history = (
                await session.execute(select(PriceHistory).where(PriceHistory.sku_id == sku_id))
            ).scalar_one()
            assert history.changed_by == "员工-manager"

    async def test_cross_merchant_sku_returns_404(self, client, db_session):
        """他商户 SKU → 404（不泄漏归属）。"""
        foreign_sku = await _seed_sku(
            db_session, merchant_id=OTHER_MERCHANT_ID, name="他店萝卜", price=Decimal("5.00")
        )

        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(foreign_sku), "new_price": 4.0},
        )
        assert res.status_code == 404

        async with db_session() as session:
            sku = await session.get(ProductSKU, foreign_sku)
            assert sku.default_sale_price == Decimal("5.00")

    async def test_nonexistent_sku_returns_404(self, client):
        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(uuid.uuid4()), "new_price": 2.0},
        )
        assert res.status_code == 404

    async def test_price_out_of_bounds_returns_422(self, client, db_session):
        """new_price ≤ 0 或 > 1000000 → 422。"""
        sku_id = await _seed_sku(db_session, price=Decimal("3.00"))
        url = "/api/v1/insights/pricing-suggestions/apply"
        for bad_price in (0, -1, 1000000.01, 1e9):
            res = await client.post(url, json={"sku_id": str(sku_id), "new_price": bad_price})
            assert res.status_code == 422, f"new_price={bad_price} 应 422"

    async def test_missing_fields_return_422(self, client):
        url = "/api/v1/insights/pricing-suggestions/apply"
        res = await client.post(url, json={"new_price": 2.0})
        assert res.status_code == 422
        res = await client.post(url, json={"sku_id": str(uuid.uuid4())})
        assert res.status_code == 422
        res = await client.post(url, json={"sku_id": "not-a-uuid", "new_price": 2.0})
        assert res.status_code == 422

    async def test_boundary_price_accepted_and_quantized(self, client, db_session):
        """价格边界：1e6 放行；第三位小数 ROUND_HALF_UP 量化入 NUMERIC(10,2)。"""
        sku_max = await _seed_sku(db_session, name="上限商品", price=Decimal("999999.00"))
        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(sku_max), "new_price": 1000000},
        )
        assert res.status_code == 200
        async with db_session() as session:
            sku = await session.get(ProductSKU, sku_max)
            assert sku.default_sale_price == Decimal("1000000.00")

        sku_frac = await _seed_sku(db_session, name="尾差商品", price=Decimal("3.00"))
        res = await client.post(
            "/api/v1/insights/pricing-suggestions/apply",
            json={"sku_id": str(sku_frac), "new_price": 2.455},
        )
        assert res.status_code == 200
        async with db_session() as session:
            sku = await session.get(ProductSKU, sku_frac)
            assert sku.default_sale_price == Decimal("2.46")

    async def test_apply_same_price_is_idempotent(self, client, db_session):
        """同价重复 apply：200 + 幂等标记，不推价签、不重复写审计。"""
        sku_id = await _seed_sku(db_session, price=Decimal("3.00"))
        url = "/api/v1/insights/pricing-suggestions/apply"

        first = await client.post(url, json={"sku_id": str(sku_id), "new_price": 2.5})
        assert first.status_code == 200
        assert first.json()["data"]["idempotent"] is False

        second = await client.post(url, json={"sku_id": str(sku_id), "new_price": 2.5})
        assert second.status_code == 200
        data = second.json()["data"]
        assert data["idempotent"] is True
        assert data["price_display_sync"] == {"synced": 0, "status": "skipped"}

        async with db_session() as session:
            histories = (
                await session.execute(select(PriceHistory).where(PriceHistory.sku_id == sku_id))
            ).scalars()
            assert len(histories.all()) == 1
            audits = (
                await session.execute(select(AuditLog).where(AuditLog.target_id == str(sku_id)))
            ).scalars()
            assert len(audits.all()) == 1
            displays = (
                await session.execute(select(PriceDisplay).where(PriceDisplay.sku_id == sku_id))
            ).scalars()
            assert len(displays.all()) == 1


class TestSyncPriceDisplayBatch:
    """sync_price_display 批量化（修 N+1）后的行为回归。"""

    async def test_sync_selected_skus_and_skip_foreign(self, client, db_session):
        """指定 sku_ids：本商户 SKU 全同步，他商户 SKU 静默跳过。"""
        own1 = await _seed_sku(db_session, name="批量A", price=Decimal("1.00"))
        own2 = await _seed_sku(db_session, name="批量B", price=Decimal("2.00"))
        foreign = await _seed_sku(
            db_session, merchant_id=OTHER_MERCHANT_ID, name="批量他店", price=Decimal("9.00")
        )

        res = await client.post(
            "/api/v1/devices/price-display/sync",
            json={"sku_ids": [str(own1), str(own2), str(foreign)]},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["code"] == 0
        assert body["message"] == "已同步 2 个价格到价目屏"

        async with db_session() as session:
            displays = (await session.execute(select(PriceDisplay))).scalars().all()
            assert len(displays) == 2
            prices = {d.sku_id: d.current_price for d in displays}
            assert prices[own1] == Decimal("1.00")
            assert prices[own2] == Decimal("2.00")
            assert foreign not in prices

    async def test_sync_is_upsert_not_duplicate(self, client, db_session):
        """已有 PriceDisplay 的 SKU 再同步：更新同一行，不产生第二条。"""
        sku_id = await _seed_sku(db_session, name="再同步", price=Decimal("1.00"))
        first = await client.post(
            "/api/v1/devices/price-display/sync", json={"sku_ids": [str(sku_id)]}
        )
        assert first.status_code == 200

        async with db_session() as session:
            sku = await session.get(ProductSKU, sku_id)
            sku.default_sale_price = Decimal("1.50")
            await session.commit()

        second = await client.post(
            "/api/v1/devices/price-display/sync", json={"sku_ids": [str(sku_id)]}
        )
        assert second.status_code == 200
        assert second.json()["message"] == "已同步 1 个价格到价目屏"

        async with db_session() as session:
            displays = (
                await session.execute(select(PriceDisplay).where(PriceDisplay.sku_id == sku_id))
            ).scalars()
            rows = displays.all()
            assert len(rows) == 1
            assert rows[0].current_price == Decimal("1.50")
            assert rows[0].sync_status == "synced"

    async def test_sync_duplicate_sku_ids_deduplicated(self, client, db_session):
        """重复传入同一 sku_id：去重后仍只落一行。"""
        sku_id = await _seed_sku(db_session, name="重复传参", price=Decimal("2.00"))
        res = await client.post(
            "/api/v1/devices/price-display/sync",
            json={"sku_ids": [str(sku_id), str(sku_id)]},
        )
        assert res.status_code == 200
        async with db_session() as session:
            displays = (
                await session.execute(select(PriceDisplay).where(PriceDisplay.sku_id == sku_id))
            ).scalars()
            assert len(displays.all()) == 1
