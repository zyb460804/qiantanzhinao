"""N2 回归测试 — SaaS 门禁链 / tenant portal 判权 / 组合支付契约。

背景：dev/test 环境默认关闭门禁（config.saas_gate_enabled=False），且 conftest
的 client fixture 覆盖了 get_current_merchant。因此「全量 pytest 全绿」只能证明
未破坏既有功能，**不能证明门禁真的会拦截**。本模块显式打开开关并直接驱动
_enforce_saas_gate，覆盖停用/欠费/放行/白名单四类路径。

覆盖缺陷：BUG-001（门禁链未接线）、BUG-008（portal 用 DB 列判权）、
BUG-002（组合支付 amount 必填致 422）。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.core.security import _enforce_saas_gate
from app.core.tenant_context import clear_tenant_id, set_tenant_id
from app.models.merchant import Merchant
from app.models.saas import Plan, Subscription, Tenant
from app.schemas.pos import PaySaleOrderRequest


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
    db, *, tenant_status: str = "active", sub_status: str | None = "active", free: bool = False
):
    """建 Plan + Tenant(+Subscription) 并把 tenant_id 写入请求上下文。

    默认建付费套餐：本模块的 402 用例断言的是「付费租户订阅失效 → 拦截」。
    ¥0 套餐是永久权益（app.core.plan_rules），门禁对免费租户不锁——免费档的
    放行与「付费档仍然拦截」由 test_free_plan_never_locked_out.py 专门覆盖。
    """
    plan = Plan(
        id=uuid.uuid4(),
        code="gate-" + uuid.uuid4().hex[:8],
        name="测试套餐",
        features={"ai_advisor": False},
        price_monthly=Decimal("0") if free else Decimal("99"),
        price_yearly=Decimal("0") if free else Decimal("990"),
    )
    db.add(plan)
    await db.flush()
    tenant = Tenant(
        id=uuid.uuid4(),
        name="门禁测试租户",
        slug="gate-" + uuid.uuid4().hex[:8],
        status=tenant_status,
        plan_id=plan.id,
    )
    db.add(tenant)
    await db.flush()
    if sub_status is not None:
        db.add(
            Subscription(
                id=uuid.uuid4(),
                tenant_id=tenant.id,
                plan_id=plan.id,
                status=sub_status,
            )
        )
    await db.commit()
    set_tenant_id(tenant.id)


@pytest.fixture(autouse=True)
def _clean_tenant_ctx():
    yield
    clear_tenant_id()


# ── BUG-001：门禁链 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_gate_disabled_is_noop(db_session, monkeypatch):
    """开关关闭（dev/test 默认）时不拦截，保证既有测试与本地库不受影响。"""
    monkeypatch.setattr(settings, "saas_gate_enabled", False)
    async with db_session() as db:
        await _enforce_saas_gate(_request("/api/v1/reports/daily"), db)  # 不抛


@pytest.mark.asyncio
async def test_suspended_tenant_returns_403(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="suspended", sub_status="active")
        with pytest.raises(HTTPException) as exc:
            await _enforce_saas_gate(_request("/api/v1/pos/orders"), db)
        assert exc.value.status_code == 403
        assert "停用" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_expired_subscription_returns_402(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status="expired")
        with pytest.raises(HTTPException) as exc:
            await _enforce_saas_gate(_request("/api/v1/reports/daily"), db)
        assert exc.value.status_code == 402


@pytest.mark.asyncio
async def test_missing_subscription_returns_402(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status=None)
        with pytest.raises(HTTPException) as exc:
            await _enforce_saas_gate(_request("/api/v1/reports/daily"), db)
        assert exc.value.status_code == 402


@pytest.mark.asyncio
async def test_active_subscription_passes(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status="active")
        await _enforce_saas_gate(_request("/api/v1/reports/daily"), db)  # 不抛


@pytest.mark.asyncio
async def test_trialing_subscription_passes(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status="trialing")
        await _enforce_saas_gate(_request("/api/v1/reports/daily"), db)  # 不抛


@pytest.mark.asyncio
async def test_tenant_portal_exempt_even_when_expired(db_session, monkeypatch):
    """欠费/停用租户仍须能访问订阅页去续费，白名单必须生效。"""
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status="expired")
        await _enforce_saas_gate(_request("/api/v1/tenant/subscription"), db)
        await _enforce_saas_gate(_request("/api/v1/tenant/invoices"), db)


@pytest.mark.asyncio
async def test_auth_paths_exempt(db_session, monkeypatch):
    monkeypatch.setattr(settings, "saas_gate_enabled", True)
    async with db_session() as db:
        await _seed(db, tenant_status="active", sub_status="expired")
        await _enforce_saas_gate(_request("/api/v1/auth/switch-merchant"), db)


# ── BUG-008：tenant portal 必须用 token claim 判权 ──────────────────


@pytest.mark.asyncio
async def test_staff_token_cannot_read_tenant_subscription(client, db_session):
    """真实场景：微信登录商户 DB 列 role 恒为 "owner"，员工 token 只改 claim。

    修复前 portal 读 merchant.role 会让 cashier 越权；修复后应 403。
    """
    async with db_session() as db:
        merchant = await db.get(Merchant, uuid.UUID(TEST_MERCHANT_ID))
        merchant.role = "owner"
        await db.commit()

    resp = await client.get(
        "/api/v1/tenant/subscription",
        headers={"X-Test-Token-Role": "cashier"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_owner_token_can_read_tenant_subscription(client, db_session):
    """反向保护：不要把正常 owner 一并挡掉。"""
    async with db_session() as db:
        merchant = await db.get(Merchant, uuid.UUID(TEST_MERCHANT_ID))
        merchant.role = "owner"
        await db.commit()

    resp = await client.get(
        "/api/v1/tenant/subscription",
        headers={"X-Test-Token-Role": "owner"},
    )
    assert resp.status_code != 403


# ── BUG-002：组合支付 amount 契约 ──────────────────────────────────


def test_combo_payment_without_amount_is_valid():
    """组合支付只传 payments 必须合法（修复前 Pydantic 直接 422）。"""
    body = PaySaleOrderRequest(payments=[{"method": "cash", "amount": 10}])
    assert body.amount is None
    assert len(body.payments) == 1


def test_single_payment_still_requires_amount():
    """单笔支付缺 amount 仍必须拒绝，避免把金额校验一起放开。"""
    with pytest.raises(ValidationError):
        PaySaleOrderRequest(method="cash")
