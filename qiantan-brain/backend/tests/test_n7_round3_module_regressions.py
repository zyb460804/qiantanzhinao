"""N7 第三轮后端模块打磨 — 11 条销项 + A2-05 行为不变回归测试。

全部使用项目现有 fixtures（client / db_session / monkeypatch），内存 SQLite +
dependency override，不写 dev 库、不执行 alembic upgrade。

覆盖：B-01 / B-02 / B-03 / B-04 / B-05 / B-06 / B-07 / B-08 / B-09 /
B-10 与 A2-05（POS 下单、批量结算的纯读预取「行为不变」断言）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.core.admin_permissions import (
    ALL_PERMISSIONS,
    DEAD_LETTER_MANAGE,
    MARKET_OPS_WRITE,
    ROLE_PERMISSIONS,
)
from app.core.admin_security import create_admin_token
from app.core.error_codes import BizHTTPException
from app.core.timezone import cst_today, utc_now
from app.models.accounts import SupplierPayable
from app.models.batch import BatchLifecycle
from app.models.catalog import ProductSKU, UnitConversion
from app.models.inventory import InventoryRecord
from app.models.preorder import Preorder
from app.models.purchase import PurchaseList
from app.models.saas import Invoice, Plan, PlatformAdmin, Subscription, Tenant
from app.routers.purchase import _set_status
from app.services.accounts_service import record_supplier_payment
from app.services.batch import create_batch, destroy_batch, lock_batch, recall_batch
from app.services.state_machine import (
    SUBSCRIPTION_TRANSITIONS,
    validate_subscription_transition,
)
from app.services.unit_conversion import convert_to_base_unit, prefetch_conversions
from app.worker import mark_overdue_invoices, send_draft_invoices


MERCH = uuid.UUID(TEST_MERCHANT_ID)
pytestmark = pytest.mark.asyncio


# ── fixtures / helpers ────────────────────────────────────────────────


@pytest_asyncio.fixture
async def make_admin(db_session):
    """按角色创建 PlatformAdmin 并返回 Bearer 头（真实鉴权链路）。"""

    async def _make(role: str) -> dict[str, str]:
        admin_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                PlatformAdmin(
                    id=admin_id,
                    email=f"n7-{role}-{admin_id.hex[:8]}@example.com",
                    password_hash="not-used-in-token-tests",
                    name=f"N7-{role}",
                    role=role,
                    is_active=True,
                )
            )
            await session.commit()
        return {"Authorization": f"Bearer {create_admin_token(admin_id, role=role)}"}

    return _make


async def _seed_stock(db_session, quantity: Decimal = Decimal("10")):
    """白菜（product 1）入库 + 商户自有 SKU 售价（与顾客自助单测试同口径）。"""
    async with db_session() as session:
        await create_batch(
            session, MERCH, 1, "白菜", "白菜-n7-b01", quantity, unit_cost=Decimal("2")
        )
        session.add(
            ProductSKU(
                merchant_id=MERCH,
                name="白菜",
                canonical_unit="斤",
                default_sale_price=Decimal("3.5"),
                is_active=True,
            )
        )
        session.add(
            InventoryRecord(
                merchant_id=MERCH,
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


async def _current_qty(client, product_id: int = 1) -> float:
    resp = await client.get("/api/v1/inventory/current")
    assert resp.status_code == 200
    for item in resp.json()["data"]:
        if item["product_id"] == product_id:
            return float(item["current_qty"])
    return 0.0


async def _customer_order(client, req_id: str = "n7-cust-001", qty: float = 2.0) -> str:
    code_resp = await client.get("/api/v1/pos/customer-stall-code")
    assert code_resp.status_code == 200
    code = code_resp.json()["data"]["code"]
    created = await client.post(
        f"/api/v1/customer/{code}/orders",
        json={"client_request_id": req_id, "items": [{"product_id": 1, "quantity": qty}]},
    )
    assert created.status_code == 200, created.text
    return created.json()["data"]["order_id"]


async def _seed_subscription_with_plan(
    db_session, *, status: str = "active", period_end: datetime | None = None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """返回 (tenant_id, subscription_id, plan_id)。"""
    plan_id, tenant_id, sub_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC).replace(tzinfo=None)
    async with db_session() as session:
        session.add(
            Plan(
                id=plan_id,
                code=f"n7-{plan_id.hex[:8]}",
                name="N7 套餐",
                is_active=True,
                price_monthly=Decimal("99.00"),
                price_yearly=Decimal("990.00"),
            )
        )
        session.add(
            Tenant(
                id=tenant_id,
                name="N7 租户",
                slug=f"n7-{tenant_id.hex[:8]}",
                status="active",
                plan_id=plan_id,
            )
        )
        session.add(
            Subscription(
                id=sub_id,
                tenant_id=tenant_id,
                plan_id=plan_id,
                billing_cycle="monthly",
                status=status,
                current_period_start=now - timedelta(days=29),
                current_period_end=period_end or (now + timedelta(days=1)),
                auto_renew=True,
            )
        )
        await session.commit()
    return tenant_id, sub_id, plan_id


# ── B-01 顾客自助单 pending 死角 ─────────────────────────────────────


class TestB01CustomerPendingDeadlock:
    async def test_confirm_then_reject_rolls_back_stock_batches_and_sale_ledger(
        self, client, db_session
    ):
        """confirm 扣库存转 pending → customer-reject 完整回滚（复用现有端点）。"""
        await _seed_stock(db_session)
        order_id = await _customer_order(client)

        confirm = await client.post(f"/api/v1/pos/orders/{order_id}/customer-confirm")
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["status"] == "pending"
        assert await _current_qty(client) == 8.0
        async with db_session() as session:
            batch = (await session.execute(select(BatchLifecycle))).scalar_one()
            assert float(batch.remaining_qty) == 8.0

        reject = await client.post(f"/api/v1/pos/orders/{order_id}/customer-reject")
        assert reject.status_code == 200, reject.text
        body = reject.json()["data"]
        assert body["status"] == "cancelled"
        assert body["rolled_back"] is True
        # 账面、批次、sale 流水全部回到确认前
        assert await _current_qty(client) == 10.0
        async with db_session() as session:
            batch = (await session.execute(select(BatchLifecycle))).scalar_one()
            assert float(batch.remaining_qty) == 10.0
            sale = (
                await session.execute(
                    select(InventoryRecord).where(InventoryRecord.event_type == "sale")
                )
            ).scalars().all()
            assert sale == []

        # 幂等：再次拒绝 409，不会二次回补
        again = await client.post(f"/api/v1/pos/orders/{order_id}/customer-reject")
        assert again.status_code == 409

    async def test_pending_confirm_reject_keeps_legacy_behaviour(self, client, db_session):
        """确认前拒绝：旧行为不变（直接 cancelled、库存不动、rolled_back=False）。"""
        await _seed_stock(db_session)
        order_id = await _customer_order(client, "n7-cust-legacy")
        reject = await client.post(f"/api/v1/pos/orders/{order_id}/customer-reject")
        assert reject.status_code == 200, reject.text
        assert reject.json()["data"]["rolled_back"] is False
        assert await _current_qty(client) == 10.0


# ── B-02 admin/operations 写端点权限门禁 ─────────────────────────────


class TestB02AdminWritePermissionGate:
    def test_new_write_permissions_registered_and_scoped(self):
        assert DEAD_LETTER_MANAGE in ALL_PERMISSIONS
        assert MARKET_OPS_WRITE in ALL_PERMISSIONS
        for role in ("super_admin", "ops_admin"):
            assert DEAD_LETTER_MANAGE in ROLE_PERMISSIONS[role]
            assert MARKET_OPS_WRITE in ROLE_PERMISSIONS[role]
        for role in ("auditor", "support_admin", "billing_admin"):
            assert DEAD_LETTER_MANAGE not in ROLE_PERMISSIONS[role]
            assert MARKET_OPS_WRITE not in ROLE_PERMISSIONS[role]

    async def test_auditor_cannot_write_dead_letters_or_complaints(self, client, make_admin):
        headers = await make_admin("auditor")
        dl_id = uuid.uuid4()
        for path in (
            f"/api/admin/dead-letters/{dl_id}/retry",
            f"/api/admin/dead-letters/{dl_id}/resolve",
        ):
            resp = await client.post(path, headers=headers)
            assert resp.status_code == 403, f"{path}: {resp.text}"
        resp = await client.put(
            f"/api/admin/market-ops/complaints/{uuid.uuid4()}/resolve",
            headers=headers,
            json={"resolution": "已处理"},
        )
        assert resp.status_code == 403, resp.text

    async def test_super_admin_passes_gate(self, client, make_admin):
        """有权限角色通过门禁：资源不存在 → 404 而非 403。"""
        headers = await make_admin("super_admin")
        resp = await client.post(
            f"/api/admin/dead-letters/{uuid.uuid4()}/retry", headers=headers
        )
        assert resp.status_code == 404, resp.text


# ── B-03 发票生命周期闭环 ───────────────────────────────────────────


class TestB03InvoiceLifecycle:
    async def test_admin_generate_from_subscription_uses_draft(
        self, client, db_session, make_admin
    ):
        """两出票入口统一为 draft（worker 恒 draft，见 test_invoice_idempotency.py:125）。"""
        _, sub_id, _ = await _seed_subscription_with_plan(db_session)
        headers = await make_admin("super_admin")
        resp = await client.post(
            f"/api/admin/invoices/generate-from-subscription/{sub_id}", headers=headers
        )
        assert resp.status_code == 200, resp.text
        async with db_session() as session:
            inv = (
                await session.execute(
                    select(Invoice).where(Invoice.subscription_id == sub_id)
                )
            ).scalar_one()
        assert inv.status == "draft"

    async def test_worker_generate_invoices_still_draft(self, db_session, monkeypatch):
        import app.worker as worker_module

        period_end = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
        _, sub_id, _ = await _seed_subscription_with_plan(
            db_session, status="active", period_end=period_end
        )
        monkeypatch.setattr(worker_module, "async_session", db_session)
        await worker_module.generate_invoices()
        async with db_session() as session:
            inv = (
                await session.execute(
                    select(Invoice).where(Invoice.subscription_id == sub_id)
                )
            ).scalar_one()
        assert inv.status == "draft"

    async def test_send_draft_then_mark_overdue_then_paid(self, client, db_session, make_admin):
        tenant_id, _, _ = await _seed_subscription_with_plan(db_session)
        now = datetime.now(UTC).replace(tzinfo=None)
        past, future = now - timedelta(days=10), now + timedelta(days=10)
        ids = {k: uuid.uuid4() for k in ("due", "future", "overdue", "sent_ok")}
        async with db_session() as session:
            session.add_all(
                [
                    Invoice(
                        id=ids["due"], tenant_id=tenant_id, invoice_no="INV-N7-DUE",
                        amount=Decimal("99"), currency="CNY", status="draft",
                        period_start=past, period_end=past + timedelta(days=30),
                        due_date=now - timedelta(days=1),
                    ),
                    Invoice(
                        id=ids["future"], tenant_id=tenant_id, invoice_no="INV-N7-FUTURE",
                        amount=Decimal("99"), currency="CNY", status="draft",
                        period_start=future, period_end=future + timedelta(days=30),
                        due_date=future + timedelta(days=7),
                    ),
                    Invoice(
                        id=ids["overdue"], tenant_id=tenant_id, invoice_no="INV-N7-OVERDUE",
                        amount=Decimal("99"), currency="CNY", status="sent",
                        due_date=now - timedelta(days=1),
                    ),
                    Invoice(
                        id=ids["sent_ok"], tenant_id=tenant_id, invoice_no="INV-N7-SENTOK",
                        amount=Decimal("99"), currency="CNY", status="sent",
                        due_date=now + timedelta(days=5),
                    ),
                ]
            )
            await session.commit()

        # draft→sent：账期已开始的票推进，未开始的保持 draft
        stats1 = await send_draft_invoices(session_factory=db_session)
        assert stats1["sent"] == 1, stats1
        async with db_session() as session:
            assert (await session.get(Invoice, ids["due"])).status == "sent"
            assert (await session.get(Invoice, ids["future"])).status == "draft"

        # sent→overdue：过期票（含刚推进的 due）置 overdue，未过期的不动
        stats2 = await mark_overdue_invoices(session_factory=db_session)
        assert stats2["overdue"] == 2, stats2
        async with db_session() as session:
            assert (await session.get(Invoice, ids["due"])).status == "overdue"
            assert (await session.get(Invoice, ids["overdue"])).status == "overdue"
            assert (await session.get(Invoice, ids["sent_ok"])).status == "sent"

        # overdue→paid：mark-paid 合法（发票生命周期闭合）
        headers = await make_admin("super_admin")
        paid = await client.post(
            f"/api/admin/invoices/{ids['overdue']}/mark-paid",
            headers=headers,
            json={"payment_method": "manual"},
        )
        assert paid.status_code == 200, paid.text
        assert paid.json()["status"] == "paid"


# ── B-04 自动续费闭环 ───────────────────────────────────────────────


class TestB04AutoRenewOnInvoicePaid:
    async def test_paid_renewal_invoice_restores_subscription_and_cycle(
        self, client, db_session, make_admin
    ):
        now = datetime.now(UTC).replace(tzinfo=None)
        tenant_id, sub_id, _ = await _seed_subscription_with_plan(
            db_session, status="past_due", period_end=now - timedelta(days=1)
        )
        async with db_session() as session:
            tenant = await session.get(Tenant, tenant_id)
            tenant.status = "suspended"  # 模拟 worker 停服
            await session.commit()

        period_start = now - timedelta(days=1)
        period_end = period_start + timedelta(days=30)
        inv_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                Invoice(
                    id=inv_id, tenant_id=tenant_id, subscription_id=sub_id,
                    invoice_no="INV-N7-RENEW", amount=Decimal("99"), currency="CNY",
                    status="sent", period_start=period_start, period_end=period_end,
                    due_date=now + timedelta(days=7),
                )
            )
            await session.commit()

        headers = await make_admin("super_admin")
        paid = await client.post(
            f"/api/admin/invoices/{inv_id}/mark-paid",
            headers=headers,
            json={"payment_method": "manual"},
        )
        assert paid.status_code == 200, paid.text

        async with db_session() as session:
            sub = await session.get(Subscription, sub_id)
            tenant = await session.get(Tenant, tenant_id)
            assert sub.status == "active"
            assert sub.current_period_start == period_start
            assert sub.current_period_end == period_end
            assert tenant.status == "active"

    async def test_non_renewal_invoice_paid_does_not_advance_cycle(
        self, client, db_session, make_admin
    ):
        """当期票（period_end <= 当前周期末）paid 不推进订阅周期。"""
        now = datetime.now(UTC).replace(tzinfo=None)
        period_end = now + timedelta(days=20)
        tenant_id, sub_id, _ = await _seed_subscription_with_plan(
            db_session, status="active", period_end=period_end
        )
        inv_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                Invoice(
                    id=inv_id, tenant_id=tenant_id, subscription_id=sub_id,
                    invoice_no="INV-N7-CURRENT", amount=Decimal("99"), currency="CNY",
                    status="sent", period_start=now - timedelta(days=10),
                    period_end=period_end,  # 与当前周期末相等，非续期票
                    due_date=now + timedelta(days=7),
                )
            )
            await session.commit()

        headers = await make_admin("super_admin")
        paid = await client.post(
            f"/api/admin/invoices/{inv_id}/mark-paid",
            headers=headers, json={"payment_method": "manual"},
        )
        assert paid.status_code == 200, paid.text
        async with db_session() as session:
            sub = await session.get(Subscription, sub_id)
            assert sub.status == "active"
            assert sub.current_period_end == period_end  # 未被改写


# ── B-05 / B-06 采购状态机 ──────────────────────────────────────────


class TestB05B06PurchaseStateMachine:
    def test_set_status_wired_to_valid_transitions(self):
        """_set_status 收口：非法流转 409 且不改状态，合法流转放行。"""
        draft = SimpleNamespace(status="draft")
        with pytest.raises(BizHTTPException) as err:
            _set_status(draft, "stored")
        assert err.value.status_code == 409
        assert draft.status == "draft"
        confirmed = SimpleNamespace(status="confirmed")
        _set_status(confirmed, "partial_arrival")
        assert confirmed.status == "partial_arrival"

    async def test_transition_endpoint_makes_three_states_reachable(self, client, db_session):
        ids = [uuid.uuid4() for _ in range(3)]
        async with db_session() as session:
            session.add_all(
                [
                    PurchaseList(id=ids[0], merchant_id=MERCH, status="confirmed"),
                    PurchaseList(id=ids[1], merchant_id=MERCH, status="confirmed"),
                    PurchaseList(id=ids[2], merchant_id=MERCH, status="stored"),
                ]
            )
            await session.commit()

        cases = [
            (ids[0], "partial_arrival", 200),
            (ids[1], "cancelled", 200),
            (ids[2], "returned", 200),
        ]
        for list_id, target, expected in cases:
            resp = await client.post(
                f"/api/v1/purchase/{list_id}/transition", json={"target": target}
            )
            assert resp.status_code == expected, resp.text
            if expected == 200:
                assert resp.json()["data"]["status"] == target

        # 非法流转 409：partial_arrival→returned（表内不允许）、
        # 终态 cancelled 复活（用 Literal 允许的 target 触发状态机 409）
        assert (
            await client.post(
                f"/api/v1/purchase/{ids[0]}/transition", json={"target": "returned"}
            )
        ).status_code == 409
        assert (
            await client.post(
                f"/api/v1/purchase/{ids[1]}/transition", json={"target": "partial_arrival"}
            )
        ).status_code == 409

    async def test_legacy_confirm_rejects_draft_and_terminal_states(self, client, db_session):
        """B-06：draft 跳步 / cancelled / returned 终态复活一律 409。"""
        ids = [uuid.uuid4() for _ in range(3)]
        async with db_session() as session:
            session.add_all(
                [
                    PurchaseList(id=ids[0], merchant_id=MERCH, status="draft"),
                    PurchaseList(id=ids[1], merchant_id=MERCH, status="cancelled"),
                    PurchaseList(id=ids[2], merchant_id=MERCH, status="returned"),
                ]
            )
            await session.commit()
        for list_id in ids:
            resp = await client.post(f"/api/v1/purchase/{list_id}/confirm", json={})
            assert resp.status_code == 409, resp.text


# ── B-07 召回/销毁单条报损 ───────────────────────────────────────────


class TestB07RecallDestroySingleWriteoff:
    async def test_single_negative_record_and_remaining_zeroed(self, db_session):
        async with db_session() as session:
            await create_batch(
                session, MERCH, 1, "白菜", "n7-recall-destroy", Decimal("5")
            )
            await session.commit()
        async with db_session() as session:
            batch = (await session.execute(select(BatchLifecycle))).scalar_one()
            bid = batch.id
            await lock_batch(session, bid, MERCH, "快检不合格", "merchant")
            await recall_batch(session, bid, MERCH, "食品安全召回")
            await destroy_batch(session, bid, MERCH, "不合格销毁")
            await session.commit()

        async with db_session() as session:
            batch = await session.get(BatchLifecycle, bid)
            assert batch.status == "destroyed"
            assert float(batch.remaining_qty) == 0.0
            records = (
                await session.execute(
                    select(InventoryRecord).where(InventoryRecord.source == "food_safety")
                )
            ).scalars().all()
            # 只有唯一一条 waste 流水、无 recall 流水，净和 == -原余量
            assert len(records) == 1
            assert records[0].event_type == "waste"
            assert sum(float(r.quantity) for r in records) == -5.0


# ── B-08 悬空 suspended 状态显式钉住（部分修复） ─────────────────────


class TestB08SuspendedExplicitlyMarked:
    def test_suspended_branch_present_but_index_excludes_it(self):
        # 现状：状态机定义层含 suspended（不能删，见报告 B-08 理由）
        assert "suspended" in SUBSCRIPTION_TRANSITIONS["past_due"]
        validate_subscription_transition("past_due", "suspended")
        # 但 DB partial unique index 不含 suspended —— 悬空风险显式钉住
        uq = next(
            i for i in Subscription.__table__.indexes if i.name == "uq_one_active_sub"
        )
        where_sql = str(uq.dialect_options["sqlite"]["where"])
        assert "suspended" not in where_sql


# ── B-09 预订单 expired 显式可达 ────────────────────────────────────


class TestB09PreorderExpireEndpoint:
    async def test_explicit_expire_overdue_only_pending(self, client, db_session):
        today = cst_today()
        ids = [uuid.uuid4() for _ in range(3)]
        async with db_session() as session:
            session.add_all(
                [
                    Preorder(
                        id=ids[0], merchant_id=MERCH, customer_name="逾期", item_name="香菜",
                        quantity=Decimal("1"), unit="斤",
                        pickup_date=today - timedelta(days=10), status="pending",
                    ),
                    Preorder(
                        id=ids[1], merchant_id=MERCH, customer_name="未来", item_name="排骨",
                        quantity=Decimal("2"), unit="斤",
                        pickup_date=today + timedelta(days=3), status="pending",
                    ),
                    Preorder(
                        id=ids[2], merchant_id=MERCH, customer_name="已核销", item_name="鱼",
                        quantity=Decimal("1"), unit="斤",
                        pickup_date=today - timedelta(days=10), status="fulfilled",
                    ),
                ]
            )
            await session.commit()

        resp = await client.post("/api/v1/ops/preorders/expire-overdue")
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["expired"] == 1
        async with db_session() as session:
            assert (await session.get(Preorder, ids[0])).status == "expired"
            assert (await session.get(Preorder, ids[1])).status == "pending"
            assert (await session.get(Preorder, ids[2])).status == "fulfilled"


# ── B-10 CST 口径与分页 cap ──────────────────────────────────────────


class TestB10CstAndPagination:
    async def test_reconciliation_tasks_limit_cap(self, client):
        for lim, expected in ((0, 422), (101, 422), (30, 200)):
            resp = await client.get("/api/v1/reconciliation/tasks", params={"limit": lim})
            assert resp.status_code == expected, resp.text

    async def test_admin_stalls_uses_cst_today(self, client, make_admin, monkeypatch):
        import app.routers.admin.operations as ops

        calls: list[bool] = []

        def fake_cst_today() -> date:
            calls.append(True)
            return date(2026, 11, 7)

        monkeypatch.setattr(ops, "cst_today", fake_cst_today)
        headers = await make_admin("super_admin")
        resp = await client.get("/api/admin/stalls", headers=headers)
        assert resp.status_code == 200, resp.text
        assert calls, "list_stalls 必须走 cst_today()，而非 _date.today()"


# ── A2-05 纯读批量预取：行为不变断言 ─────────────────────────────────


class TestA205PrefetchBehaviourUnchanged:
    async def test_prefetched_conversion_matches_default_path(self, db_session):
        """SKU 专属因子优先 / 恒等换算 / 无规则，两条路径结果逐字一致。"""
        sku_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                ProductSKU(
                    id=sku_id, merchant_id=MERCH, name="番茄",
                    canonical_unit="斤", is_active=True,
                )
            )
            session.add(
                UnitConversion(
                    merchant_id=MERCH, from_unit="筐", to_unit="斤",
                    factor=Decimal("45"), sku_id=sku_id,
                )
            )
            session.add(
                UnitConversion(
                    merchant_id=MERCH, from_unit="筐", to_unit="斤",
                    factor=Decimal("40"), sku_id=None,
                )
            )
            await session.commit()

        async with db_session() as session:
            rows = await prefetch_conversions(session, MERCH)
            sku = await session.get(ProductSKU, sku_id)
            default = await convert_to_base_unit(session, sku_id, Decimal("2"), "筐")
            prefetched = await convert_to_base_unit(
                session, sku_id, Decimal("2"), "筐", sku=sku, conversions=rows
            )
            assert default == (Decimal("90"), "斤")
            assert prefetched == default  # 专属 45 优先于通用 40，结果不变
            assert await convert_to_base_unit(session, sku_id, Decimal("3"), "斤") == (
                Decimal("3"), "斤"
            )
            assert await convert_to_base_unit(
                session, sku_id, Decimal("3"), "斤", sku=sku, conversions=rows
            ) == (Decimal("3"), "斤")
            assert await convert_to_base_unit(session, sku_id, Decimal("1"), "袋") is None
            assert await convert_to_base_unit(
                session, sku_id, Decimal("1"), "袋", sku=sku, conversions=rows
            ) is None

    async def test_pos_order_with_conversion_deducts_base_unit_stock_unchanged(
        self, client, db_session
    ):
        """A2-05 改动后 POS 下单金额 / FIFO 库存扣减与既有口径一致。"""
        sku_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                ProductSKU(
                    id=sku_id, merchant_id=MERCH, name="白菜",
                    canonical_unit="斤", default_sale_price=Decimal("2"), is_active=True,
                )
            )
            await session.flush()
            await create_batch(
                session, MERCH, 1, "白菜", "n7-prefetch", Decimal("100"),
                sku_id=sku_id, unit_cost=Decimal("1"),
            )
            session.add(
                UnitConversion(
                    merchant_id=MERCH, from_unit="筐", to_unit="斤",
                    factor=Decimal("45"), sku_id=sku_id,
                )
            )
            await session.commit()

        resp = await client.post(
            "/api/v1/pos/orders",
            json={
                "client_id": "n7-prefetch-001",
                "payment_method": "cash",
                "items": [
                    {
                        "product_id": 1, "sku_id": str(sku_id), "quantity": 2,
                        "unit": "筐", "unit_price": 90,
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["total_amount"] == 180.0
        async with db_session() as session:
            batch = (await session.execute(select(BatchLifecycle))).scalar_one()
            assert float(batch.remaining_qty) == 10.0  # 100 - 2×45

    async def test_batch_settlement_prefetch_keeps_payment_status(self, db_session):
        """A2-05 批量预取后 record_supplier_payment 的核销/付款状态口径不变。"""
        supplier_id = uuid.uuid4()
        list_a, list_b = uuid.uuid4(), uuid.uuid4()
        p1, p2 = uuid.uuid4(), uuid.uuid4()
        async with db_session() as session:
            session.add_all(
                [
                    PurchaseList(id=list_a, merchant_id=MERCH, status="stored"),
                    PurchaseList(id=list_b, merchant_id=MERCH, status="stored"),
                    SupplierPayable(
                        id=p1, merchant_id=MERCH, supplier_id=supplier_id,
                        direction="purchase", amount=Decimal("50"),
                        purchase_list_id=list_a, settled=False,
                        settled_amount=Decimal("0"), note="n7-a",
                    ),
                    SupplierPayable(
                        id=p2, merchant_id=MERCH, supplier_id=supplier_id,
                        direction="purchase", amount=Decimal("30"),
                        purchase_list_id=list_b, settled=False,
                        settled_amount=Decimal("0"), note="n7-b",
                    ),
                ]
            )
            await session.commit()

        async with db_session() as session:
            await record_supplier_payment(
                session,
                merchant_id=MERCH,
                supplier_id=supplier_id,
                payable_ids=[p1, p2],
                amount=Decimal("80"),
                idempotency_key="n7-settle-001",
            )
            await session.commit()

        async with db_session() as session:
            a = await session.get(PurchaseList, list_a)
            b = await session.get(PurchaseList, list_b)
            assert a.payment_status == "paid" and b.payment_status == "paid"
            assert a.paid_amount == Decimal("50") and b.paid_amount == Decimal("30")
