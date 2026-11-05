"""P1 修复回归测试（QA 2026-10-10 轮 findings，2026-10-11 修复验证）。

覆盖：
- A-F02：DELETE /catalog/skus/{id} 权限门禁 —— cashier 403 / owner 200，
  且 owner 可经 PUT {"is_active": true} 恢复（停用后无恢复路径的另一半）
- B-F01：10 个写入口净化 —— XSS/CSV/SQL 载荷不再原样落库
  （pos 订单+挂单 customer_name/note、staff 姓名 create+update、
  ops/waste notes、ops 赊账档案 notes+customer_name、shares 姓名+备注、
  devices 设备名、reconciliation 渠道名、feedback 内容、SKU 别名）
- E-F01：进货批次已有下游出库消费 → void 409；未消费 → 正常撤销
- C-F01：沙盘净利公式修双扣 —— net = revenue − cost + salvage 恒等式 +
  基准方案同口径 + 固定需求下过量进货更亏（不再"卖得越多亏得越多"）
"""

from __future__ import annotations

import sys
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select


sys.path.insert(0, str(Path(__file__).parent.parent))

from tests.conftest import TEST_MERCHANT_ID

from app.models.accounts import CustomerCreditProfile
from app.models.batch import BatchLifecycle
from app.models.catalog import ProductAlias, ProductSKU
from app.models.device import Device
from app.models.feedback import MerchantFeedback
from app.models.helper_share import HelperShare
from app.models.inventory import InventoryRecord
from app.models.payment import PaymentChannel
from app.models.pos import SaleOrder
from app.models.staff import StaffMember
from app.services.batch import create_batch
from app.services.simulator import simulate_what_if


MERCHANT_A = uuid.UUID(TEST_MERCHANT_ID)

XSS_NAME = "<script>alert(99)</script>测试甲"
XSS_NOTE = "<script>alert(99)</script>备注内容"


async def _seed_sku(db_session, name: str = "回归番茄") -> ProductSKU:
    async with db_session() as session:
        sku = ProductSKU(
            id=uuid.uuid4(),
            merchant_id=MERCHANT_A,
            name=name,
            canonical_unit="斤",
            default_sale_price=Decimal("5.00"),
        )
        session.add(sku)
        await session.commit()
        await session.refresh(sku)
        return sku


async def _seed_batch(db_session, label: str, qty: int = 5):
    """为 product_id=1 种可售批次（POS 下单有超卖拦截，需先备库存）。"""
    async with db_session() as session:
        await create_batch(
            session,
            merchant_id=MERCHANT_A,
            product_id=1,
            product_name="白菜",
            batch_label=label,
            quantity=qty,
            purchase_time=datetime.now(),
        )
        await session.commit()


class TestAF02SkuDeletePermission:
    """DELETE /catalog/skus/{id} 门禁：cashier 403，owner 200，恢复路径可用。"""

    async def test_cashier_cannot_deactivate_owner_sku(self, client, db_session):
        sku = await _seed_sku(db_session)
        resp = await client.delete(
            f"/api/v1/catalog/skus/{sku.id}", headers={"X-Test-Token-Role": "cashier"}
        )
        assert resp.status_code == 403, resp.text

        async with db_session() as session:
            row = await session.get(ProductSKU, sku.id)
        assert row.is_active is True, "cashier 无权停用，SKU 必须仍活跃"

    async def test_owner_can_deactivate_and_reactivate(self, client, db_session):
        sku = await _seed_sku(db_session)
        resp = await client.delete(f"/api/v1/catalog/skus/{sku.id}")
        assert resp.status_code == 200
        assert resp.json()["code"] == 0

        # 恢复路径：PUT is_active=true（A-F02 的"无恢复路径"缺口由既有 update_sku 覆盖）
        resp2 = await client.put(f"/api/v1/catalog/skus/{sku.id}", json={"is_active": True})
        assert resp2.status_code == 200, resp2.text

        async with db_session() as session:
            row = await session.get(ProductSKU, sku.id)
        assert row.is_active is True


class TestBF01Sanitization:
    """10 个写入口的净化回归：载荷中的 <script> 不允许原样落库。"""

    async def test_pos_order_customer_name_and_note(self, client, db_session):
        await _seed_batch(db_session, "bf01-pos")
        resp = await client.post(
            "/api/v1/pos/orders",
            json={
                "client_id": "bf01-" + uuid.uuid4().hex[:8],
                "payment_method": "cash",
                "customer_name": XSS_NAME,
                "note": XSS_NOTE,
                "items": [{"product_id": 1, "quantity": 1, "unit_price": 2.0}],
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert "<script" not in (data.get("customer_name") or "")

        async with db_session() as session:
            row = await session.get(SaleOrder, uuid.UUID(data["order_id"]))
        assert row is not None
        assert "<" not in (row.customer_name or "")
        assert "<" not in (row.note or "")

    async def test_pos_hold_order_customer_name_and_note(self, client, db_session):
        await _seed_batch(db_session, "bf01-hold")
        resp = await client.post(
            "/api/v1/pos/orders/hold",
            json={
                "client_id": "bf01h-" + uuid.uuid4().hex[:8],
                "customer_name": XSS_NAME,
                "note": XSS_NOTE,
                "items": [{"product_id": 1, "quantity": 1, "unit_price": 2.0}],
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert "<script" not in (data.get("customer_name") or "")

        async with db_session() as session:
            row = await session.get(SaleOrder, uuid.UUID(data["order_id"]))
        assert row is not None
        assert "<" not in (row.customer_name or "")
        assert "<" not in (row.note or "")

    async def test_staff_name_create_and_update(self, client, db_session):
        resp = await client.post(
            "/api/v1/staff",
            json={"name": XSS_NAME, "role": "cashier", "pin_code": "1234"},
        )
        assert resp.status_code == 200, resp.text
        staff_id = resp.json()["data"]["staff_id"]
        assert "<script" not in resp.json()["data"]["name"]

        resp2 = await client.put(
            f"/api/v1/staff/{staff_id}", json={"name": "<img src=x onerror=alert(1)>李四"}
        )
        assert resp2.status_code == 200, resp2.text

        async with db_session() as session:
            row = await session.get(StaffMember, uuid.UUID(staff_id))
        # 净化口径=剥危险字符（<>"'`），字母保留但 HTML 标签结构被摧毁，
        # 与 catalog 既有落库原文（scriptalert(1)/script）一致。
        assert "<" not in (row.name or "")
        assert ">" not in (row.name or "")

    async def test_waste_notes_sanitized(self, client, db_session):
        async with db_session() as session:
            await create_batch(
                session,
                merchant_id=MERCHANT_A,
                product_id=1,
                product_name="白菜",
                batch_label="bf01-waste",
                quantity=5,
                purchase_time=datetime.now(),
            )
            await session.commit()

        resp = await client.post(
            "/api/v1/ops/waste",
            json={
                "product_id": 1,
                "quantity": 1,
                "unit": "斤",
                "reason": "其他",
                "notes": XSS_NOTE,
            },
        )
        assert resp.status_code == 200, resp.text
        record_id = resp.json()["data"]["record_id"]

        async with db_session() as session:
            row = await session.get(InventoryRecord, uuid.UUID(record_id))
        assert row is not None
        assert "<" not in (row.notes or "")

    async def test_credit_profile_notes_and_customer_name(self, client, db_session):
        resp = await client.post(
            "/api/v1/ops/customers/credit-profile",
            json={
                "customer_name": XSS_NAME,
                "notes": XSS_NOTE,
                "is_blocked": False,
            },
        )
        assert resp.status_code == 200, resp.text
        profile_id = resp.json()["data"]["id"]

        async with db_session() as session:
            row = await session.get(CustomerCreditProfile, uuid.UUID(profile_id))
        assert row is not None
        assert "<" not in (row.customer_name or "")
        assert "<" not in (row.notes or "")

    async def test_helper_share_staff_name_and_note(self, client, db_session):
        resp = await client.post(
            "/api/v1/shares",
            json={
                "staff_name": XSS_NAME,
                "basis": "fixed",
                "amount": 10,
                "note": XSS_NOTE,
            },
        )
        assert resp.status_code == 200, resp.text
        share_id = resp.json()["data"]["id"]

        async with db_session() as session:
            row = await session.get(HelperShare, uuid.UUID(share_id))
        assert row is not None
        assert "<" not in (row.staff_name or "")
        assert "<" not in (row.note or "")

    async def test_device_name_sanitized(self, client, db_session):
        resp = await client.post(
            "/api/v1/devices",
            json={"device_type": "scale", "device_name": XSS_NAME},
        )
        assert resp.status_code == 200, resp.text
        device_id = resp.json()["data"]["device_id"]

        async with db_session() as session:
            row = await session.get(Device, uuid.UUID(device_id))
        assert row is not None
        assert "<" not in (row.device_name or "")

    async def test_payment_channel_name_sanitized(self, client, db_session):
        resp = await client.post(
            "/api/v1/reconciliation/channels",
            json={"channel": XSS_NAME, "fee_rate": 0.006},
        )
        assert resp.status_code == 200, resp.text
        channel_id = resp.json()["data"]["id"]

        async with db_session() as session:
            row = await session.get(PaymentChannel, uuid.UUID(channel_id))
        assert row is not None
        assert "<" not in (row.channel or "")

    async def test_feedback_content_sanitized(self, client, db_session):
        resp = await client.post("/api/v1/feedback", json={"content": XSS_NOTE})
        assert resp.status_code == 200, resp.text
        feedback_id = resp.json()["data"]["feedback_id"]

        async with db_session() as session:
            row = await session.get(MerchantFeedback, uuid.UUID(feedback_id))
        assert row is not None
        assert "<" not in (row.content or "")

    async def test_sku_alias_sanitized(self, client, db_session):
        sku = await _seed_sku(db_session)
        resp = await client.post(
            f"/api/v1/catalog/skus/{sku.id}/aliases",
            json={"alias": "<b>bold</b>西红柿别名"},
        )
        assert resp.status_code == 200, resp.text
        alias_id = resp.json()["data"]["alias_id"]

        async with db_session() as session:
            row = await session.get(ProductAlias, uuid.UUID(alias_id))
        assert row is not None
        assert "<" not in (row.alias or "")


class TestEF01VoidConsumedPurchase:
    """进货批次有下游消费 → void 409；未消费 → 正常撤销。"""

    async def _seed_purchase_with_batch(self, db_session, label: str, qty: int = 10):
        async with db_session() as session:
            record = InventoryRecord(
                merchant_id=MERCHANT_A,
                product_id=1,
                quantity=Decimal(qty),
                unit="斤",
                event_type="purchase",
                event_time=datetime.now(),
                batch_label=label,
            )
            session.add(record)
            await session.flush()
            await create_batch(
                session,
                merchant_id=MERCHANT_A,
                product_id=1,
                product_name="白菜",
                batch_label=label,
                quantity=qty,
                purchase_time=datetime.now(),
            )
            await session.commit()
            await session.refresh(record)
            return record

    async def test_void_purchase_with_downstream_consumption_rejected(self, client, db_session):
        record = await self._seed_purchase_with_batch(db_session, "bf01-void-consumed")
        # 模拟下游已消费 3 斤（销售/报损扣减批次余量）
        async with db_session() as session:
            batch = (
                (
                    await session.execute(
                        select(BatchLifecycle).where(
                            BatchLifecycle.batch_label == "bf01-void-consumed"
                        )
                    )
                )
                .scalars()
                .first()
            )
            batch.remaining_qty = Decimal("7")
            await session.commit()

        resp = await client.post(
            f"/api/v1/inventory/{record.id}/void", json={"reason": "测试撤销"}
        )
        assert resp.status_code == 409, resp.text
        assert "下游" in resp.json()["detail"]

        async with db_session() as session:
            row = await session.get(InventoryRecord, record.id)
        assert row.is_voided is False, "被拒后不得留下半撤销状态"

    async def test_void_unconsumed_purchase_still_works(self, client, db_session):
        record = await self._seed_purchase_with_batch(db_session, "bf01-void-clean")
        resp = await client.post(
            f"/api/v1/inventory/{record.id}/void", json={"reason": "测试撤销"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["code"] == 0

        async with db_session() as session:
            row = await session.get(InventoryRecord, record.id)
        assert row.is_voided is True


class TestCF01SimulatorFormula:
    """沙盘净利修双扣：net = revenue − cost + salvage 恒等式与方向断言。"""

    def test_net_profit_identity_with_waste(self):
        """净利恒等式：revenue − 已售成本 − 损耗（等价 revenue − cost + salvage）。"""
        result = simulate_what_if(
            purchase_qty=10,
            unit_cost=2.0,
            unit_price=5.0,
            product_name="白菜",
            estimated_sales_base=3.5,
        )
        out = result["output"]
        est, waste = out["estimated_sales"], out["waste_qty"]
        expected = round(3.5 * 5.0 - 10 * 2.0 + (10 - est - waste) * 2.0, 2)
        assert out["net_profit"] == expected
        # 旧公式（双扣）会得到 revenue − cost − waste_loss，必须不等
        old_buggy = round(est * 5.0 - 10 * 2.0 - waste * 2.0, 2)
        assert out["net_profit"] != old_buggy or waste == 0

    def test_overstock_still_loses_less_than_double_count(self):
        """固定需求 10 斤：进 10（无损耗）净利 = 25 − 20 = 5；进 20 更亏但
        亏额只含一次损耗（旧公式会把损耗扣两次）。"""
        base = dict(unit_cost=2.0, unit_price=2.5, product_name="白菜", estimated_sales_base=10.0)
        buy_exact = simulate_what_if(purchase_qty=10, **base)["output"]
        buy_double = simulate_what_if(purchase_qty=20, **base)["output"]
        assert buy_exact["net_profit"] == 5.0
        expected = round(
            10 * 2.5
            - 20 * 2.0
            + (20 - buy_double["estimated_sales"] - buy_double["waste_qty"]) * 2.0,
            2,
        )
        assert buy_double["net_profit"] == expected
        # 固定需求下过量进货更亏（方向正确），但不至于"卖得越多亏得越多"
        assert buy_double["net_profit"] < buy_exact["net_profit"]

    def test_more_sales_with_more_stock_improves_profit(self):
        """需求跟得上的前提下多进多卖应更赚（修复前方向可能反转）。"""
        base = dict(unit_cost=2.0, unit_price=5.0, product_name="白菜", estimated_sales_base=15.0)
        buy10 = simulate_what_if(purchase_qty=10, **base)["output"]
        buy15 = simulate_what_if(purchase_qty=15, **base)["output"]
        assert buy15["net_profit"] > buy10["net_profit"]

    def test_baseline_uses_same_formula(self):
        """基准方案与模拟方案同口径（都含 salvage），improvement 才有可比性。"""
        result = simulate_what_if(
            purchase_qty=20,
            unit_cost=2.0,
            unit_price=15.0,
            product_name="白菜",
            estimated_sales_base=10.0,
            avg_historical_price=10.0,  # 涨价 → mult=0.7 → 基准也有损耗
        )
        cmp = result["comparison"]
        assert cmp["improvement"] == round(
            result["output"]["net_profit"] - cmp["baseline_net_profit"], 2
        )
