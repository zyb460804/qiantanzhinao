"""目录 DELETE 端点族集成测试 — /api/v1/catalog/{aliases,specs,supplier-products,
unit-conversions,suppliers,skus} 的删除语义。

覆盖清单：
1. 软删除族（保留行、置 is_active=False，历史数据可追溯）：
   - DELETE /skus/{id}、/specs/{id}、/suppliers/{id} → code=0，DB 行仍在且
     is_active=False；供应商停用不丢质量评分字段
2. 硬删除族（行物理删除）：
   - DELETE /aliases/{id}、/unit-conversions/{id}、/supplier-products/{id}
     → code=0，DB 行消失
3. 跨商户越权：对他商户的资源删除 → 404（实现为"存在性遮蔽"而非 403），
   且不改动他商户的数据；换本商户身份重试可成功
4. 不存在的 ID → 404，detail 语义正确
5. 删除后列表确认：别名/供应商报价删除后，对应 GET 列表不再包含该条目
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from tests.conftest import TEST_MERCHANT_ID

from app.models.catalog import (
    ProductAlias,
    ProductSKU,
    ProductSpecification,
    Supplier,
    SupplierProduct,
    UnitConversion,
)
from app.models.merchant import Merchant


MERCHANT_A = uuid.UUID(TEST_MERCHANT_ID)
MERCHANT_B = uuid.uuid4()  # 隔离用另一商户


async def _seed_catalog(db_session):
    """一次种齐六类资源（A 商户主体 + B 商户越权样本），返回实体字典。"""
    async with db_session() as session:
        session.add(Merchant(id=MERCHANT_B, name="隔壁摊", business_type="水果"))

        # 显式预生成 id：关联实体构造时就要引用，避免依赖 flush 后的默认值
        sku = ProductSKU(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            name="番茄",
            canonical_unit="斤",
            default_sale_price=Decimal("5.00"),
        )
        sku_b = ProductSKU(
            id=uuid.uuid4(), merchant_id=MERCHANT_B, name="番茄B", canonical_unit="斤"
        )

        alias = ProductAlias(id=uuid.uuid4(), merchant_id=MERCHANT_A, sku_id=sku.id, alias="西红柿")
        alias_b = ProductAlias(
            id=uuid.uuid4(), merchant_id=MERCHANT_B, sku_id=sku_b.id, alias="洋柿子B"
        )

        spec = ProductSpecification(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            sku_id=sku.id,
            name="大果",
            price_delta=Decimal("1.00"),
        )
        spec_b = ProductSpecification(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_B,
            sku_id=sku_b.id,
            name="大果B",
            price_delta=Decimal("1.00"),
        )

        conv = UnitConversion(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            from_unit="筐",
            to_unit="斤",
            factor=Decimal("45.0000"),
        )
        conv_b = UnitConversion(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_B,
            from_unit="筐",
            to_unit="斤",
            factor=Decimal("60.0000"),
        )

        supplier = Supplier(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            name="老王",
            contact="13800000000",
            # 供应商带质量评分：验证停用是软删除、评分不丢
            shortage_rate=Decimal("3.50"),
            composite_score=Decimal("88.00"),
        )
        supplier_b = Supplier(id=uuid.uuid4(), merchant_id=MERCHANT_B, name="老李B")

        sp = SupplierProduct(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            supplier_id=supplier.id,
            sku_id=sku.id,
            last_price=Decimal("4.50"),
            min_order_qty=Decimal("20.00"),
        )
        sp_b = SupplierProduct(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_B,
            supplier_id=supplier_b.id,
            sku_id=sku_b.id,
        )

        session.add_all(
            [
                sku,
                sku_b,
                alias,
                alias_b,
                spec,
                spec_b,
                conv,
                conv_b,
                supplier,
                supplier_b,
                sp,
                sp_b,
            ]
        )
        await session.commit()

        return {
            "sku": sku,
            "sku_b": sku_b,
            "alias": alias,
            "alias_b": alias_b,
            "spec": spec,
            "spec_b": spec_b,
            "conv": conv,
            "conv_b": conv_b,
            "supplier": supplier,
            "supplier_b": supplier_b,
            "sp": sp,
            "sp_b": sp_b,
        }


class TestSoftDeleteFamily:
    """skus / specs / suppliers —— 停用语义（行保留 + is_active=False）。"""

    async def test_delete_sku_deactivates_instead_of_removing_row(self, client, db_session):
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/skus/{seeded['sku'].id}")
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        assert "已停用" in payload["message"]
        assert "番茄" in payload["message"]

        async with db_session() as session:
            row = await session.get(ProductSKU, seeded["sku"].id)
        assert row is not None, "SKU 停用后行必须保留（软删除）"
        assert row.is_active is False

    async def test_delete_spec_deactivates_and_keeps_price_delta(self, client, db_session):
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/specs/{seeded['spec'].id}")
        assert response.status_code == 200
        assert response.json() == {"code": 0, "message": "规格已停用", "data": None}

        async with db_session() as session:
            row = await session.get(ProductSpecification, seeded["spec"].id)
        assert row is not None
        assert row.is_active is False
        assert row.price_delta == Decimal("1.00")

    async def test_delete_supplier_deactivates_but_keeps_quality_scores(self, client, db_session):
        """供应商停用是软删除：质量评分/联系方式等档案数据必须保留（审计追溯）。"""
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/suppliers/{seeded['supplier'].id}")
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        assert "已停用" in payload["message"] and "老王" in payload["message"]

        async with db_session() as session:
            row = await session.get(Supplier, seeded["supplier"].id)
        assert row is not None
        assert row.is_active is False
        assert row.shortage_rate == Decimal("3.50")
        assert row.composite_score == Decimal("88.00")
        assert row.contact == "13800000000"


class TestHardDeleteFamily:
    """aliases / unit-conversions / supplier-products —— 物理删除语义。"""

    async def test_delete_alias_removes_row_and_list_no_longer_contains_it(
        self, client, db_session
    ):
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/aliases/{seeded['alias'].id}")
        assert response.status_code == 200
        assert response.json() == {"code": 0, "message": "别名已删除", "data": None}

        async with db_session() as session:
            assert await session.get(ProductAlias, seeded["alias"].id) is None

        list_response = await client.get(f"/api/v1/catalog/skus/{seeded['sku'].id}/aliases")
        assert list_response.status_code == 200
        aliases = [item["alias"] for item in list_response.json()["data"]]
        assert "西红柿" not in aliases

    async def test_delete_unit_conversion_removes_row(self, client, db_session):
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/unit-conversions/{seeded['conv'].id}")
        assert response.status_code == 200
        assert response.json() == {"code": 0, "message": "换算已删除", "data": None}

        async with db_session() as session:
            assert await session.get(UnitConversion, seeded["conv"].id) is None

    async def test_delete_supplier_product_removes_link_and_list_confirms(self, client, db_session):
        seeded = await _seed_catalog(db_session)
        response = await client.delete(f"/api/v1/catalog/supplier-products/{seeded['sp'].id}")
        assert response.status_code == 200
        assert response.json() == {"code": 0, "message": "已解除关联", "data": None}

        async with db_session() as session:
            assert await session.get(SupplierProduct, seeded["sp"].id) is None

        list_response = await client.get(
            f"/api/v1/catalog/suppliers/{seeded['supplier'].id}/products"
        )
        assert list_response.status_code == 200
        sp_ids = [item["id"] for item in list_response.json()["data"]]
        assert str(seeded["sp"].id) not in sp_ids


class TestCrossTenantAndMissingResource:
    """越权与不存在资源：一律 404 存在性遮蔽，且不动他商户数据。"""

    async def test_cross_merchant_delete_returns_404_and_keeps_target_intact(
        self, client, db_session
    ):
        """A 商户删 B 商户的六类资源 → 全部 404，B 的数据分毫未动。"""
        seeded = await _seed_catalog(db_session)
        targets = [
            (f"/api/v1/catalog/skus/{seeded['sku_b'].id}", "SKU不存在"),
            (f"/api/v1/catalog/aliases/{seeded['alias_b'].id}", "别名不存在"),
            (f"/api/v1/catalog/specs/{seeded['spec_b'].id}", "规格不存在"),
            (
                f"/api/v1/catalog/unit-conversions/{seeded['conv_b'].id}",
                "换算不存在",
            ),
            (f"/api/v1/catalog/suppliers/{seeded['supplier_b'].id}", "供应商不存在"),
            (
                f"/api/v1/catalog/supplier-products/{seeded['sp_b'].id}",
                "关联不存在",
            ),
        ]
        for url, expected_detail in targets:
            response = await client.delete(url)
            assert response.status_code == 404, f"{url} 跨商户删除应为 404"
            assert response.json()["detail"] == expected_detail

        async with db_session() as session:
            assert (await session.get(ProductSKU, seeded["sku_b"].id)).is_active is True
            assert await session.get(ProductAlias, seeded["alias_b"].id) is not None
            assert await session.get(ProductSpecification, seeded["spec_b"].id) is not None
            assert await session.get(UnitConversion, seeded["conv_b"].id) is not None
            assert (await session.get(Supplier, seeded["supplier_b"].id)).is_active is True
            assert await session.get(SupplierProduct, seeded["sp_b"].id) is not None

    async def test_owner_merchant_can_delete_own_resource_after_404_probe(self, client, db_session):
        """B 商户身份（X-Test-Merchant-Id）删自己的资源 → 成功（正反向对照）。"""
        seeded = await _seed_catalog(db_session)
        headers = {"X-Test-Merchant-Id": str(MERCHANT_B)}
        response = await client.delete(
            f"/api/v1/catalog/aliases/{seeded['alias_b'].id}", headers=headers
        )
        assert response.status_code == 200
        assert response.json()["code"] == 0

        async with db_session() as session:
            assert await session.get(ProductAlias, seeded["alias_b"].id) is None

    async def test_missing_id_returns_404_for_every_delete_endpoint(self, client):
        """随机不存在 ID：六类端点均 404，不误报成功。"""
        random_id = uuid.uuid4()
        endpoints = [
            f"/api/v1/catalog/skus/{random_id}",
            f"/api/v1/catalog/aliases/{random_id}",
            f"/api/v1/catalog/specs/{random_id}",
            f"/api/v1/catalog/unit-conversions/{random_id}",
            f"/api/v1/catalog/suppliers/{random_id}",
            f"/api/v1/catalog/supplier-products/{random_id}",
        ]
        for url in endpoints:
            response = await client.delete(url)
            assert response.status_code == 404, f"{url} 不存在资源应为 404"
            assert "不存在" in response.json()["detail"]

    async def test_malformed_uuid_returns_422(self, client):
        """路径参数非 UUID → 422 参数校验，而非 500。"""
        response = await client.delete("/api/v1/catalog/skus/not-a-uuid")
        assert response.status_code == 422
