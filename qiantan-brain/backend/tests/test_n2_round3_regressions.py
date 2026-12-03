"""N2 第三轮 · A6 后端修复回归测试（13 条清单）。

覆盖：stock-flow / product-ranking 权限 403、天气并发冲突不 500、
幂等作用域含商户、错误信封含 detail、顾客查单第二因子、dev mock 稳定
openid、CST 配额月界、月报别名、分页 cap；另含索引声明、meta.total、
catalog 早返回形状等兼容式修复的形状断言。

全部走项目现有 fixtures（内存 SQLite + dependency override），不触碰
qiantan_dev.db；迁移链 upgrade head 由 test_migration_alignment.py 在
临时库验证，本文件只做模型/迁移文件的静态与元数据核对。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers
from tests.conftest import TEST_MERCHANT_ID

import app.models  # noqa: F401  触发全模型注册进 Base.metadata
from app.config import settings
from app.core.error_codes import ErrorCode
from app.core.idempotency_middleware import _scope_identity
from app.core.pagination import paged_envelope
from app.core.security import create_access_token, wechat_code2session
from app.core.timezone import cst_today
from app.database import Base
from app.models.catalog import ProductSKU
from app.models.customer import CustomerStallCode
from app.models.environment import EnvironmentRecord
from app.models.idempotency import IdempotencyRecord
from app.models.pos import SaleOrder
from app.models.saas import Tenant, UsageRecord


STOCK_FLOW_PARAMS = {"start": "2026-01-01", "end": "2026-01-02"}


# ═══════════════════════════════════════════════════════════════
# A3-01 / A4-04：报表权限与月报别名
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_stock_flow_cashier_without_view_profit_is_403(client):
    """A3-01：cashier 无 view_profit 访问 stock-flow → 403（修复前 200）。"""
    resp = await client.get(
        "/api/v1/reports/stock-flow",
        params=STOCK_FLOW_PARAMS,
        headers={"X-Test-Token-Role": "cashier"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_stock_flow_owner_is_allowed(client):
    """A3-01：owner（默认角色）不受影响 → 200，兼容既有功能。"""
    resp = await client.get("/api/v1/reports/stock-flow", params=STOCK_FLOW_PARAMS)
    assert resp.status_code == 200
    assert resp.json()["code"] == 0


@pytest.mark.asyncio
async def test_product_ranking_also_requires_view_profit(client):
    """A3-01 复核：/product-ranking 同族经营数据，一并补挂 view_profit。"""
    denied = await client.get(
        "/api/v1/reports/product-ranking", headers={"X-Test-Token-Role": "cashier"}
    )
    assert denied.status_code == 403
    allowed = await client.get("/api/v1/reports/product-ranking")
    assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_monthly_report_period_aliases_are_additive(client):
    """A4-04：保留全部 week_* 旧字段，追加同值 period_* 别名。"""
    resp = await client.get("/api/v1/reports/monthly")
    assert resp.status_code == 200
    data = resp.json()["data"]
    for legacy in (
        "week_revenue",
        "week_profit",
        "week_gross_profit",
        "week_purchase_cost",
        "week_estimated_cogs",
        "last_week_revenue",
        "period",
        "daily_trends",
    ):
        assert legacy in data, f"旧字段 {legacy} 不得删除（前端依赖）"
    assert data["period"] == "30d"
    assert data["period_revenue"] == data["week_revenue"]
    assert data["period_profit"] == data["week_profit"]
    assert data["period_gross_profit"] == data["week_gross_profit"]
    assert data["period_purchase_cost"] == data["week_purchase_cost"]
    assert data["last_period_revenue"] == data["last_week_revenue"]


# ═══════════════════════════════════════════════════════════════
# A2-02 / A2-05：天气 forecast 并发冲突与去重
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_weather_forecast_repeat_calls_are_idempotent(client, db_session, monkeypatch):
    """A2-02/A2-05：重复调用按 date+city 去重，不重复落库、不 500。"""
    monkeypatch.setattr(settings, "weather_api_key", "")
    city = "N2幂等城"
    first = await client.get("/api/v1/env/forecast", params={"days": 3, "city": city})
    second = await client.get("/api/v1/env/forecast", params={"days": 3, "city": city})
    assert first.status_code == 200
    assert second.status_code == 200
    async with db_session() as session:
        count = (
            await session.execute(
                select(func.count(EnvironmentRecord.id)).where(EnvironmentRecord.city == city)
            )
        ).scalar_one()
    assert count == 3, "重复冷启动不得重复插入"


class _FakeScalars:
    def all(self):
        return []


class _FakeResult:
    def scalars(self):
        return _FakeScalars()


class _FakeDB:
    """get_forecast 所需的最小 DB 接口，用于精确注入 commit 阶段冲突。

    ASGI 集成路径在内存 SQLite（StaticPool 单连接）上并发两请求会因连接
    交错在 sqlite 层触发 UNIQUE(tenants.slug) 等无关冲突，无法稳定复现
    「业务层并发写天气缓存」；这里直接对端点函数注入，精确覆盖 A2-02 的
    ``except IntegrityError → rollback`` 分支。
    """

    def __init__(self, commit_conflict: bool = False):
        self.added: list = []
        self.commit_conflict = commit_conflict
        self.rolled_back = False
        self.commits = 0

    async def execute(self, stmt):
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1
        if self.commit_conflict:
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    async def rollback(self):
        self.rolled_back = True


def _fake_forecast(city: str, days: int):
    today = cst_today()
    return [
        {"date": today + timedelta(days=i), "city": city, "source": "mock"}
        for i in range(days)
    ]


@pytest.mark.asyncio
async def test_weather_forecast_commit_conflict_is_swallowed(monkeypatch):
    """A2-02：commit 抛 IntegrityError → rollback 后静默返回 code=0，不 500。"""
    import app.routers.environment as env_mod

    async def fake(city, days):
        return _fake_forecast(city, days)

    monkeypatch.setattr(env_mod, "get_forecast_env", fake)
    db = _FakeDB(commit_conflict=True)
    resp = await env_mod.get_forecast(
        city="N2冲突城", days=2, merchant_id=uuid.uuid4(), db=db
    )
    assert resp["code"] == 0
    assert db.commits == 1
    assert db.rolled_back is True
    assert len(db.added) == 2


@pytest.mark.asyncio
async def test_weather_forecast_concurrent_conflicts_are_swallowed(monkeypatch):
    """A2-02：两个并发冷启动，后提交者撞 UNIQUE → 均静默返回、无异常（不 500）。"""
    import app.routers.environment as env_mod

    async def fake(city, days):
        return _fake_forecast(city, days)

    monkeypatch.setattr(env_mod, "get_forecast_env", fake)
    db_ok = _FakeDB(commit_conflict=False)
    db_conflict = _FakeDB(commit_conflict=True)
    results = await asyncio.gather(
        env_mod.get_forecast(city="N2并发城", days=2, merchant_id=uuid.uuid4(), db=db_ok),
        env_mod.get_forecast(
            city="N2并发城", days=2, merchant_id=uuid.uuid4(), db=db_conflict
        ),
    )
    assert all(r["code"] == 0 for r in results)
    assert db_ok.rolled_back is False
    assert db_conflict.rolled_back is True


# ═══════════════════════════════════════════════════════════════
# A2-03 / A2-04：幂等作用域与错误信封
# ═══════════════════════════════════════════════════════════════


def _scope_of(token: str, extra_headers: dict | None = None) -> str:
    headers = {"authorization": f"Bearer {token}"}
    if extra_headers:
        headers.update(extra_headers)
    principal, merchant_id = _scope_identity(Headers(headers), {"client": ("test", 0)})
    return f"{principal}:{merchant_id}"


def test_idempotency_scope_includes_merchant_id():
    """A2-03：tenant_id 带商户后缀，不同商户作用域互不相同。"""
    m1, m2 = uuid.uuid4(), uuid.uuid4()
    s1 = _scope_of(create_access_token(m1))
    s2 = _scope_of(create_access_token(m2))
    assert s1.endswith(f":{m1}") and s2.endswith(f":{m2}")
    assert s1 != s2


def test_idempotency_scope_ignores_spoofed_merchant_header():
    """A2-03：绝不信任请求头里的 merchant_id，只取已验证 token claim。"""
    merchant = uuid.uuid4()
    token = create_access_token(merchant)
    _principal, merchant_id = _scope_identity(
        Headers(
            {
                "authorization": f"Bearer {token}",
                "x-merchant-id": str(uuid.uuid4()),
            }
        ),
        {"client": ("test", 0)},
    )
    assert merchant_id == str(merchant)


def test_idempotency_scope_degrades_to_empty_without_token():
    """A2-03：无 token 时 merchant_id 安全降级为空串。"""
    _principal, merchant_id = _scope_identity(Headers(), {"client": ("test", 0)})
    assert merchant_id == ""


@pytest.mark.asyncio
async def test_idempotency_record_tenant_id_contains_merchant(auth_client, db_session, monkeypatch):
    """A2-03：实际落库的幂等记录 tenant_id 含当前商户后缀。"""

    async def fake_code2session(code: str) -> str:
        return "n2-idem-scope-openid"

    monkeypatch.setattr("app.routers.auth.wechat_code2session", fake_code2session)
    login = await auth_client.post("/api/v1/auth/wechat-login", json={"code": "n2-idem-scope"})
    assert login.status_code == 200
    token = login.json()["data"]["token"]
    merchant_id = login.json()["data"]["merchant"]["id"]
    resp = await auth_client.post(
        "/api/v1/feedback",
        json={"content": "作用域回归"},
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "n2-scope-key-0001"},
    )
    assert resp.status_code == 200
    async with db_session() as session:
        rec = (
            await session.execute(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "n2-scope-key-0001"
                )
            )
        ).scalar_one_or_none()
    assert rec is not None
    assert rec.tenant_id.endswith(f":{merchant_id}")


@pytest.mark.asyncio
async def test_idempotency_invalid_key_error_envelope_has_detail(auth_client):
    """A2-04：格式非法 → 400 + 5 位业务码 40001 + detail/message 全保留。"""
    resp = await auth_client.post(
        "/api/v1/feedback",
        json={"content": "x"},
        headers={"Idempotency-Key": "xx"},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == int(ErrorCode.PARAM_MISSING) == 40001
    assert body["detail"] == "Idempotency-Key 格式无效"
    assert body["message"] == "Idempotency-Key 格式无效"


@pytest.mark.asyncio
async def test_idempotency_conflict_error_envelope_has_detail(auth_client, monkeypatch):
    """A2-04：幂等键冲突 → 409 + 40904 + detail（小程序 catch 依赖）。"""

    async def fake_code2session(code: str) -> str:
        return "n2-idem-conflict-openid"

    monkeypatch.setattr("app.routers.auth.wechat_code2session", fake_code2session)
    login = await auth_client.post("/api/v1/auth/wechat-login", json={"code": "n2-idem-conflict"})
    token = login.json()["data"]["token"]
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "n2-conflict-key-01"}
    first = await auth_client.post(
        "/api/v1/feedback", json={"content": "第一次内容"}, headers=headers
    )
    second = await auth_client.post(
        "/api/v1/feedback", json={"content": "第二次内容"}, headers=headers
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    body = second.json()
    assert body["code"] == int(ErrorCode.IDEMPOTENCY_CONFLICT) == 40904
    assert "detail" in body and body["detail"]
    assert body["message"] == body["detail"]


# ═══════════════════════════════════════════════════════════════
# A3-02 / A3-03：顾客查单第二因子与 pos_router 门禁
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_customer_order_status_second_factor(client, db_session):
    """A3-02：新单查单需签发码匹配；NULL 历史单保持旧行为（兼容存量）。"""
    code_a = (await client.get("/api/v1/pos/customer-stall-code")).json()["data"]["code"]
    code_b = "n2-other-stall01"
    mid = uuid.UUID(TEST_MERCHANT_ID)
    async with db_session() as session:
        session.add(CustomerStallCode(merchant_id=mid, code=code_b, is_active=True))
        session.add(
            SaleOrder(
                merchant_id=mid,
                order_no="N2-ORDER-A",
                status="pending_confirm",
                source="customer",
                source_stall_code=code_a,
                total_amount=Decimal("1"),
            )
        )
        session.add(
            SaleOrder(
                merchant_id=mid,
                order_no="N2-ORDER-LEGACY",
                status="pending_confirm",
                source="customer",
                source_stall_code=None,
                total_amount=Decimal("1"),
            )
        )
        await session.commit()
        rows = (await session.execute(select(SaleOrder.id, SaleOrder.order_no))).all()
    order_a = next(i for i, no in rows if no == "N2-ORDER-A")
    legacy = next(i for i, no in rows if no == "N2-ORDER-LEGACY")

    ok = await client.get(f"/api/v1/customer/{code_a}/orders/{order_a}")
    assert ok.status_code == 200
    denied = await client.get(f"/api/v1/customer/{code_b}/orders/{order_a}")
    assert denied.status_code == 404, "持其它有效码不得查询签发码不同的订单"
    legacy_ok = await client.get(f"/api/v1/customer/{code_b}/orders/{legacy}")
    assert legacy_ok.status_code == 200, "source_stall_code 为 NULL 的历史单保持旧行为"


@pytest.mark.asyncio
async def test_pos_router_sensitive_endpoints_require_role(client):
    """A3-03：reset 收窄 owner/manager；无经营权限角色被拦（customer-pending）。"""
    # cashier 有 credit_sale（可确认/拒绝/看待确认列表），但 reset 需 owner/manager
    reset = await client.post(
        "/api/v1/pos/customer-stall-code/reset",
        json={},
        headers={"X-Test-Token-Role": "cashier"},
    )
    assert reset.status_code == 403
    owner_reset = await client.post("/api/v1/pos/customer-stall-code/reset", json={})
    assert owner_reset.status_code == 200
    # purchaser 无 credit_sale → 待确认列表被拦
    pending = await client.get(
        "/api/v1/pos/orders/customer-pending",
        headers={"X-Test-Token-Role": "purchaser"},
    )
    assert pending.status_code == 403
    owner_pending = await client.get("/api/v1/pos/orders/customer-pending")
    assert owner_pending.status_code == 200


# ═══════════════════════════════════════════════════════════════
# A4-01：dev mock 稳定 openid（生产 fail-closed 不变）
# ═══════════════════════════════════════════════════════════════


def _force_dev_mock(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "debug", True)
    monkeypatch.setattr(settings, "wechat_appid", "")
    monkeypatch.setattr(settings, "wechat_secret", "")


@pytest.mark.asyncio
async def test_dev_mock_openid_is_stable_per_code(monkeypatch):
    """A4-01：同一 code 稳定映射同一 dev_openid（E2E 可复用同一商户）。"""
    _force_dev_mock(monkeypatch)
    a = await wechat_code2session("n2-stable-code-001")
    b = await wechat_code2session("n2-stable-code-001")
    c = await wechat_code2session("n2-stable-code-002")
    assert a == b
    assert a != c
    assert a.startswith("dev_openid_")


@pytest.mark.asyncio
async def test_dev_mock_production_still_fail_closed(monkeypatch):
    """A4-01：生产 fail-closed 完全不变（无凭证 → 503，绝不降级）。"""
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(settings, "wechat_appid", "")
    monkeypatch.setattr(settings, "wechat_secret", "")
    with pytest.raises(HTTPException) as exc:
        await wechat_code2session("n2-stable-code-001")
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_dev_mock_login_reuses_same_merchant(auth_client, monkeypatch):
    """A4-01：同 code 两次 wechat-login 落同一商户（不再每次 INSERT 新商户）。"""
    _force_dev_mock(monkeypatch)
    r1 = await auth_client.post("/api/v1/auth/wechat-login", json={"code": "n2-e2e-code"})
    r2 = await auth_client.post("/api/v1/auth/wechat-login", json={"code": "n2-e2e-code"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["data"]["merchant"]["id"] == r2.json()["data"]["merchant"]["id"]
    assert r2.json()["data"]["is_new"] is False


# ═══════════════════════════════════════════════════════════════
# A2-06：配额 CST 口径
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_record_usage_uses_cst_today(db_session, monkeypatch):
    """A2-06：record_usage 的 recorded_date 走 cst_today()（格式不变）。"""
    from app.core import quota as quota_mod

    tenant_id = uuid.uuid4()
    async with db_session() as session:
        session.add(Tenant(id=tenant_id, name="N2日界", slug=f"n2-day-{uuid.uuid4().hex[:8]}"))
        await session.commit()

    frozen = date(2026, 11, 1)
    monkeypatch.setattr(quota_mod, "cst_today", lambda: frozen)
    async with db_session() as session:
        await quota_mod.record_usage(session, tenant_id, "api_calls", 3)
    async with db_session() as session:
        rows = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.tenant_id == tenant_id)
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].recorded_date == "2026-11-01"
    assert rows[0].value == 3


@pytest.mark.asyncio
async def test_get_current_usage_uses_cst_month_boundary(db_session, monkeypatch):
    """A2-06：CST 月初（= UTC 前一日）用量计入 CST 月，而非 UTC 自然月。

    冻结 cst_today()=2026-11-01，此时 UTC 仍可能是 2026-10-31；旧实现按
    UTC 月前缀 '2026-10' 会把 11-01 的用量漏计。新实现按 CST 月界
    [2026-11-01, 2026-12-01) 过滤。
    """
    from app.core import quota as quota_mod

    tenant_id = uuid.uuid4()
    async with db_session() as session:
        session.add(Tenant(id=tenant_id, name="N2月界", slug=f"n2-mon-{uuid.uuid4().hex[:8]}"))
        await session.commit()

    frozen = date(2026, 11, 1)
    monkeypatch.setattr(quota_mod, "cst_today", lambda: frozen)
    async with db_session() as session:
        session.add(
            UsageRecord(
                tenant_id=tenant_id, metric="api_calls", recorded_date="2026-11-01", value=7
            )
        )
        session.add(
            UsageRecord(
                tenant_id=tenant_id, metric="api_calls", recorded_date="2026-10-31", value=5
            )
        )
        await session.commit()

    async with db_session() as session:
        current = await quota_mod.get_current_usage(session, tenant_id, "api_calls")
    assert current == 7, "CST 11 月用量须计入 11 月；UTC 10-31 那笔不得计入"


# ═══════════════════════════════════════════════════════════════
# A2-07 / A3-04 / A3-06：分页 cap、分页信封、早返回形状
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_pagination_caps_tightened(client):
    """A2-07：le=100 端点超限 422；stock-flow page 上限收紧到 1000。"""
    cases = [
        ("/api/v1/expenses", {"start": "2026-01-01", "end": "2026-01-31", "limit": 101}),
        ("/api/v1/expenses/invoices", {"limit": 101}),
        ("/api/v1/loyalty", {"limit": 101}),
        ("/api/v1/reports/stock-flow", {**STOCK_FLOW_PARAMS, "page": 1001}),
    ]
    for path, params in cases:
        resp = await client.get(path, params=params)
        assert resp.status_code == 422, f"{path} {params} 应 422，实际 {resp.status_code}"
    # 合法区间内不受影响
    ok = await client.get("/api/v1/loyalty", params={"limit": 100})
    assert ok.status_code == 200


def test_paged_envelope_helper_shape():
    """A3-04：paged_envelope 返回 {page,limit,total}，total 可兜底推断。"""
    items = [1, 2, 3]
    assert paged_envelope(items, 2, 20, 57) == {"page": 2, "limit": 20, "total": 57}
    assert paged_envelope(items, 1, 20, None)["total"] == 3


@pytest.mark.asyncio
async def test_list_endpoints_expose_meta_total_with_array_data(client):
    """A3-04：补 meta.total 且不把 data 数组改成对象。"""
    for path in ("/api/v1/voice/logs", "/api/v1/inventory/stocktake/history"):
        resp = await client.get(path)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert isinstance(body["data"], list)
        assert "total" in body["meta"]
        assert isinstance(body["meta"]["total"], int)
        assert body["meta"]["page"] >= 1


@pytest.mark.asyncio
async def test_supplier_recommend_early_return_has_full_shape(client, db_session):
    """A3-06：无关联供应商的早返回分支也返回 alternatives/total_candidates。"""
    sku_id = uuid.uuid4()
    async with db_session() as session:
        session.add(
            ProductSKU(
                id=sku_id,
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                name="N2无供应商SKU",
                canonical_unit="斤",
                shelf_life_hours=72,
                is_active=True,
            )
        )
        await session.commit()
    resp = await client.post(
        "/api/v1/catalog/suppliers/recommend", params={"sku_id": str(sku_id)}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["recommendation"] is None
    assert data["alternatives"] == []
    assert data["total_candidates"] == 0


# ═══════════════════════════════════════════════════════════════
# A2-01：索引声明（模型）与迁移元数据（单 head / down_revision）
# ═══════════════════════════════════════════════════════════════


def test_n2_composite_indexes_declared_in_models():
    """A2-01：9 个复合/关联索引在 ORM __table_args__ 中声明且列序正确。"""
    expected = {
        "ix_inventory_records_merchant_event_time": ("merchant_id", "event_time"),
        "ix_sale_orders_merchant_created_at": ("merchant_id", "created_at"),
        "ix_payments_merchant_created_at": ("merchant_id", "created_at"),
        "ix_voice_logs_merchant_created_at": ("merchant_id", "created_at"),
        "ix_customer_receivables_merchant_created_at": ("merchant_id", "created_at"),
        "ix_supplier_payables_merchant_created_at": ("merchant_id", "created_at"),
        "ix_sale_order_items_order_id": ("order_id",),
        "ix_sale_order_items_merchant_sku": ("merchant_id", "sku_id"),
        "ix_current_inventory_merchant_sku": ("merchant_id", "sku_id"),
    }
    found = {}
    for table in Base.metadata.tables.values():
        for idx in table.indexes:
            if idx.name in expected:
                found[idx.name] = tuple(c.name for c in idx.columns)
    assert found == expected, f"索引声明缺失或列序不符: {set(expected) - set(found)}"


def test_n2_migration_revision_and_down_revision():
    """A2-01/A3-02：新迁移 down_revision 指向 m3n4p5q6r7s8（单 head 链）。"""
    versions = Path(__file__).resolve().parent.parent / "migrations" / "versions"
    path = versions / "n2r3s4t5u6v7_add_n2_indexes_and_source_stall_code.py"
    text = path.read_text(encoding="utf-8")
    assert 'revision: str = "n2r3s4t5u6v7"' in text
    assert 'down_revision: str | None = "m3n4p5q6r7s8"' in text
    assert "source_stall_code" in text
    assert "op.drop_index" in text
