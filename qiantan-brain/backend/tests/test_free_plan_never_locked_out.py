"""¥0 套餐永不停服 —— 回归测试。

缺陷（2026-11-24 隔离副本实证，报告 qa/2026-11-24/）：租户接入给每个租户建
``trialing`` 订阅 + 固定周期；worker 到期扫描把 trialing 一律标 ``past_due``，
门禁随即 402「订阅已逾期，请续费后使用」，15 天后 ``expired`` 并自动停服。
¥0 套餐没有可付的续期票，于是「摊主免费版」试用期满后被整体锁在门外：

  A. 租户没有订阅行（未跑 seed 的环境里懒建的默认租户）→ 402 未找到订阅记录
  B. worker 日跑，免费版 30 天试用到期                      → 402 订阅已逾期
  C. 再过 15 天                                              → 403 租户已被停用

修复后的规则（app.core.plan_rules）：¥0 套餐是永久权益。本模块覆盖门禁放行、
worker 滚周期 / 不停服 / 不出零元票，以及「付费档行为不变」的反向保护。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from starlette.requests import Request

import app.worker as worker_module
from app.config import settings
from app.core.plan_rules import is_free_plan
from app.core.security import _enforce_saas_gate
from app.core.tenant_context import clear_tenant_id, set_tenant_id
from app.core.timezone import utc_now
from app.models.saas import Invoice, Plan, Subscription, Tenant

PAID = (Decimal("99"), Decimal("990"))
FREE = (Decimal("0"), Decimal("0"))


def _request(path: str) -> Request:
    """构造最小可用的 Starlette Request（只需 url.path）。"""
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("test", 1234),
            "server": ("test", 80),
            "root_path": "",
        }
    )


async def _seed(
    db_session,
    *,
    sub_plan_free: bool = True,
    tenant_plan_free: bool | None = None,
    tenant_status: str = "active",
    sub_status: str | None = "trialing",
    period_end=None,
    period_start=None,
    billing_cycle: str = "monthly",
    auto_renew: bool = True,
    trial_ends_at=None,
):
    """建 租户（+可选订阅），返回 (tenant_id, subscription_id | None)。

    ``tenant_plan_free`` 单独控制租户当前套餐（默认与订阅同一套餐），用于
    「付费订阅过期后租户已降回免费套餐」的场景。
    """
    tag = uuid.uuid4().hex[:8]
    paid_plan = Plan(
        id=uuid.uuid4(), code="paid-" + tag, name="付费套餐",
        price_monthly=PAID[0], price_yearly=PAID[1],
    )
    free_plan = Plan(
        id=uuid.uuid4(), code="free-" + tag, name="免费套餐",
        price_monthly=FREE[0], price_yearly=FREE[1],
    )
    async with db_session() as db:
        db.add_all([paid_plan, free_plan])
        await db.flush()
        if tenant_plan_free is None:
            tenant_plan_free = sub_plan_free
        tenant = Tenant(
            id=uuid.uuid4(),
            name="永不停服测试租户",
            slug="nf-" + tag,
            status=tenant_status,
            plan_id=(free_plan if tenant_plan_free else paid_plan).id,
            trial_ends_at=trial_ends_at,
        )
        db.add(tenant)
        await db.flush()
        sub_id = None
        if sub_status is not None:
            sub = Subscription(
                id=uuid.uuid4(),
                tenant_id=tenant.id,
                plan_id=(free_plan if sub_plan_free else paid_plan).id,
                status=sub_status,
                billing_cycle=billing_cycle,
                current_period_start=period_start,
                current_period_end=period_end,
                auto_renew=auto_renew,
            )
            db.add(sub)
            await db.flush()
            sub_id = sub.id
        await db.commit()
        set_tenant_id(tenant.id)
        return tenant.id, sub_id


async def _snapshot(db_session, model, obj_id) -> dict:
    """在 session 内把整行拍成普通字典，避免返回脱离 session 的 ORM 对象。"""
    async with db_session() as db:
        obj = await db.get(model, obj_id)
        return {c.name: getattr(obj, c.name) for c in model.__table__.columns}


async def _invoices_for(db_session, subscription_id) -> int:
    async with db_session() as db:
        return len((await db.scalars(select(Invoice).where(Invoice.subscription_id == subscription_id))).all())


@pytest.fixture(autouse=True)
def _clean_tenant_ctx():
    yield
    clear_tenant_id()


@pytest.fixture
def gate_on(monkeypatch) -> None:
    """dev/test 默认关门禁；本模块的门禁用例显式打开。"""
    monkeypatch.setattr(settings, "saas_gate_enabled", True)


@pytest.fixture
def worker_db(monkeypatch, db_session):
    """worker job 默认连模块级 async_session；指向本用例的测试库。"""
    monkeypatch.setattr(worker_module, "async_session", db_session)
    return db_session


# ── 规则判定 ──────────────────────────────────────────────────────


def test_is_free_plan_rule():
    free = Plan(code="f", name="f", price_monthly=Decimal("0"), price_yearly=Decimal("0"))
    yearly_only = Plan(code="g", name="g", price_monthly=Decimal("0"), price_yearly=Decimal("9.9"))
    paid = Plan(code="p", name="p", price_monthly=Decimal("9.9"), price_yearly=Decimal("99"))
    assert is_free_plan(free) is True
    assert is_free_plan(yearly_only) is False  # 任一周期收费即付费
    assert is_free_plan(paid) is False
    assert is_free_plan(None) is False  # 无套餐行 → 不算免费（门禁 fail-closed）


# ── 门禁：免费档放行，付费档照旧拦截 ──────────────────────────────


class TestGate:
    @pytest.mark.parametrize("sub_status", [None, "past_due", "expired", "canceled"])
    async def test_free_tenant_passes_regardless_of_subscription(self, db_session, gate_on, sub_status):
        """场景 A / B：免费租户没有订阅行、或订阅已被 worker 标逾期/过期，都不锁。"""
        await _seed(db_session, sub_plan_free=True, sub_status=sub_status)
        async with db_session() as db:
            await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)  # 不抛

    async def test_paid_tenant_without_subscription_returns_402(self, db_session, gate_on):
        await _seed(db_session, sub_plan_free=False, sub_status=None)
        async with db_session() as db:
            with pytest.raises(HTTPException) as exc:
                await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)
        assert exc.value.status_code == 402
        assert "未找到订阅记录" in str(exc.value.detail)

    async def test_paid_tenant_past_due_returns_402(self, db_session, gate_on):
        await _seed(db_session, sub_plan_free=False, sub_status="past_due")
        async with db_session() as db:
            with pytest.raises(HTTPException) as exc:
                await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)
        assert exc.value.status_code == 402
        assert "订阅已逾期" in str(exc.value.detail)

    async def test_free_tenant_suspended_by_admin_still_403(self, db_session, gate_on):
        """免费不豁免人为停用：管理员停用的租户照样 403（门禁 1 先于门禁 2）。"""
        await _seed(db_session, sub_plan_free=True, tenant_status="suspended")
        async with db_session() as db:
            with pytest.raises(HTTPException) as exc:
                await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)
        assert exc.value.status_code == 403

    async def test_tenant_without_plan_and_subscription_returns_402(self, db_session, gate_on):
        """fail-closed：既没绑套餐又没订阅的租户仍然拦截。"""
        tenant_id, _ = await _seed(db_session, sub_plan_free=True, sub_status=None)
        async with db_session() as db:
            tenant = await db.get(Tenant, tenant_id)
            tenant.plan_id = None
            await db.commit()
        async with db_session() as db:
            with pytest.raises(HTTPException) as exc:
                await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)
        assert exc.value.status_code == 402


# ── worker：到期扫描 / 自动停服 / 出票 ─────────────────────────────


class TestWorkerExpiry:
    async def test_free_trial_rolls_forward_instead_of_past_due(self, worker_db):
        """场景 B 的根治：免费订阅到期 → active 且周期前移，绝不 past_due。"""
        now = utc_now()
        old_end = now - timedelta(days=1)
        tenant_id, sub_id = await _seed(
            worker_db, sub_plan_free=True, sub_status="trialing",
            period_start=old_end - timedelta(days=30), period_end=old_end,
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "active"
        assert sub["current_period_end"] == old_end + timedelta(days=30)
        assert sub["current_period_start"] == old_end
        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "active"

    async def test_free_subscription_catches_up_multiple_missed_cycles(self, worker_db):
        """worker 停跑数月后重启：一次补齐到未来的周期（月付 30 天/期）。"""
        now = utc_now()
        old_end = now - timedelta(days=100)
        _, sub_id = await _seed(
            worker_db, sub_plan_free=True, sub_status="active",
            period_start=old_end - timedelta(days=30), period_end=old_end,
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "active"
        assert sub["current_period_end"] == old_end + timedelta(days=120)
        assert sub["current_period_start"] == old_end + timedelta(days=90)

    async def test_yearly_free_subscription_rolls_by_365_days(self, worker_db):
        now = utc_now()
        old_end = now - timedelta(days=1)
        _, sub_id = await _seed(
            worker_db, sub_plan_free=True, sub_status="trialing", billing_cycle="yearly",
            period_start=old_end - timedelta(days=365), period_end=old_end,
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "active"
        assert sub["current_period_end"] == old_end + timedelta(days=365)

    async def test_paid_trial_still_becomes_past_due(self, worker_db):
        """反向保护：付费订阅到期行为不变，照旧 past_due。"""
        now = utc_now()
        tenant_id, sub_id = await _seed(
            worker_db, sub_plan_free=False, sub_status="trialing",
            period_start=now - timedelta(days=31), period_end=now - timedelta(days=1),
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "past_due"
        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "active"  # 未满 15 天不停服

    async def test_free_tenant_is_never_auto_suspended(self, worker_db):
        """场景 C 的根治：免费订阅即便已是 expired + 逾期满 15 天，租户也不停服。"""
        now = utc_now()
        tenant_id, _ = await _seed(
            worker_db, sub_plan_free=True, sub_status="expired",
            period_end=now - timedelta(days=16),
        )
        await worker_module.check_subscription_expiry()

        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "active"

    async def test_paid_tenant_still_auto_suspended_after_15_days(self, worker_db):
        """反向保护：付费订阅逾期满 15 天 → expired + 租户停服，行为不变。"""
        now = utc_now()
        tenant_id, sub_id = await _seed(
            worker_db, sub_plan_free=False, sub_status="past_due",
            period_end=now - timedelta(days=16),
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "expired"
        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "suspended"

    async def test_tenant_downgraded_to_free_not_suspended_by_old_paid_sub(self, worker_db):
        """付费订阅过期后管理员已把租户降回免费套餐：旧订阅的过期不连坐停服。"""
        now = utc_now()
        tenant_id, sub_id = await _seed(
            worker_db, sub_plan_free=False, tenant_plan_free=True, sub_status="past_due",
            period_end=now - timedelta(days=16),
        )
        await worker_module.check_subscription_expiry()

        sub = await _snapshot(worker_db, Subscription, sub_id)
        assert sub["status"] == "expired"
        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "active"

    async def test_free_plan_skips_renewal_invoice(self, worker_db):
        """零元续期票不出：没人会去标记已付，只会堆成永远挂账的 sent 单。"""
        now = utc_now()
        _, free_sub = await _seed(
            worker_db, sub_plan_free=True, sub_status="active",
            period_start=now - timedelta(days=29), period_end=now + timedelta(days=1),
        )
        _, paid_sub = await _seed(
            worker_db, sub_plan_free=False, sub_status="active",
            period_start=now - timedelta(days=29), period_end=now + timedelta(days=1),
        )
        await worker_module.generate_invoices()

        assert await _invoices_for(worker_db, free_sub) == 0
        assert await _invoices_for(worker_db, paid_sub) == 1  # 付费档续期票照常生成

    async def test_trial_tenant_on_free_plan_becomes_active_not_expired(self, worker_db):
        """租户级试用到期：免费套餐没有订阅也不算「已过期」。"""
        tenant_id, _ = await _seed(
            worker_db, sub_plan_free=True, sub_status=None,
            tenant_status="trial", trial_ends_at=utc_now() - timedelta(hours=2),
        )
        await worker_module.check_trial_expiry()

        tenant = await _snapshot(worker_db, Tenant, tenant_id)
        assert tenant["status"] == "active"
