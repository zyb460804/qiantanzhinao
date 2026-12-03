"""Node 2 Worker C 回归测试。

覆盖 Admin 审计原子性、配额、订阅状态机、CST 时区统一、多租户防御与静态检查修复。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.config import Settings
from app.core.admin_security import create_admin_token
from app.core.invoicing import invoice_no_prefix, next_invoice_no
from app.core.quota import get_current_usage, record_usage
from app.core.timezone import CST, utc_now
from app.models.admin_audit import AdminAuditLog
from app.models.catalog import ProductSKU, ProductSpecification
from app.models.device import Device
from app.models.inventory import InventoryRecord
from app.models.market import Market, MarketComplaint
from app.models.merchant import Merchant
from app.models.saas import Plan, PlatformAdmin, Subscription, Tenant, UsageRecord
from app.routers.admin import dashboard as admin_dashboard_mod
from app.routers.admin import operations as admin_operations_mod
from app.services import anomaly_detector as anomaly_mod
from app.services import channel_bill_download as bill_download_mod


@pytest_asyncio.fixture
async def super_admin_headers(db_session):
    admin_id = uuid.uuid4()
    async with db_session() as session:
        session.add(
            PlatformAdmin(
                id=admin_id,
                email="worker-c-admin@example.com",
                password_hash="not-used-in-token-tests",
                name="Worker C 超管",
                role="super_admin",
                is_active=True,
            )
        )
        await session.commit()
    token = create_admin_token(admin_id, role="super_admin")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
class TestBE025AuditAndQuotaAtomicity:
    async def test_resolve_complaint_persists_audit_log(
        self, client, db_session, super_admin_headers
    ):
        """BE-025: admin_resolve_complaint 必须在 commit 之前写入审计日志。"""
        market_id = uuid.uuid4()
        complaint_id = uuid.uuid4()
        async with db_session() as session:
            session.add(Market(id=market_id, name="朝阳农贸市场", address="朝阳路 1 号"))
            session.add(
                MarketComplaint(
                    id=complaint_id,
                    market_id=market_id,
                    complainant="张阿姨",
                    complaint_type="weight",
                    description="短斤少两",
                    status="open",
                )
            )
            await session.commit()

        resp = await client.put(
            f"/api/admin/market-ops/complaints/{complaint_id}/resolve",
            headers=super_admin_headers,
            json={"resolution": "已复秤并退赔差价"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "resolved"

        async with db_session() as session:
            audit_rows = (
                (
                    await session.execute(
                        select(AdminAuditLog).where(
                            AdminAuditLog.action == "market.complaint.resolve",
                            AdminAuditLog.resource_id == str(complaint_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audit_rows) == 1
            assert json.loads(audit_rows[0].detail or "{}") == {"resolution": "已复秤并退赔差价"}

    async def test_record_usage_commit_false_respects_rollback(self, db_session):
        """BE-025: quota.record_usage(commit=False) 仅 flush，不提前提交事务。"""
        tenant_id = uuid.uuid4()
        async with db_session() as session:
            session.add(Tenant(id=tenant_id, name="配额事务测试租户", slug=uuid.uuid4().hex[:10]))
            await session.commit()

        async with db_session() as session:
            await record_usage(session, tenant_id, "api_calls", 7, commit=False)
            assert await get_current_usage(session, tenant_id, "api_calls") == 7
            await session.rollback()

        async with db_session() as session:
            assert await get_current_usage(session, tenant_id, "api_calls") == 0

    async def test_manual_record_usage_bounds_and_atomic_audit(
        self, client, db_session, super_admin_headers
    ):
        """BE-025: RecordUsageRequest.value 校验 [1, 1_000_000] 且用量+审计同事务落库。"""
        tenant_id = uuid.uuid4()
        plan_id = uuid.uuid4()
        async with db_session() as session:
            session.add(
                Plan(
                    id=plan_id,
                    code=f"uplan-{uuid.uuid4().hex[:6]}",
                    name="测试套餐",
                    max_api_calls_monthly=100,
                )
            )
            session.add(
                Tenant(
                    id=tenant_id,
                    name="用量边界租户",
                    slug=uuid.uuid4().hex[:10],
                    plan_id=plan_id,
                )
            )
            await session.commit()

        for bad_val in (0, -5, 1_000_001):
            resp = await client.post(
                f"/api/admin/usage/{tenant_id}/record",
                headers=super_admin_headers,
                json={"metric": "api_calls", "value": bad_val},
            )
            assert resp.status_code == 422, f"value={bad_val} should fail validation"

        ok = await client.post(
            f"/api/admin/usage/{tenant_id}/record",
            headers=super_admin_headers,
            json={"metric": "api_calls", "value": 15},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["added"] == 15

        async with db_session() as session:
            assert await get_current_usage(session, tenant_id, "api_calls") == 15
            audits = (
                (
                    await session.execute(
                        select(AdminAuditLog).where(
                            AdminAuditLog.action == "manual_record_usage",
                            AdminAuditLog.resource_id == str(tenant_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 1
            assert json.loads(audits[0].detail or "{}")["after"] == 15


@pytest.mark.asyncio
class TestBE026BE017BE027AdminOpsAndPlans:
    async def test_list_stalls_only_joins_active_subscriptions_without_duplicates(
        self, client, db_session, super_admin_headers
    ):
        """BE-026: list_stalls 只关联有效订阅 (trialing/active/past_due)，不重复行。"""
        plan_id = uuid.uuid4()
        tenant_active = uuid.uuid4()
        tenant_canceled = uuid.uuid4()
        m_active = uuid.uuid4()
        m_canceled = uuid.uuid4()
        async with db_session() as session:
            session.add(Plan(id=plan_id, code=f"st-{uuid.uuid4().hex[:6]}", name="摊位套餐"))
            session.add_all(
                [
                    Tenant(id=tenant_active, name="活跃租户", slug=uuid.uuid4().hex[:10]),
                    Tenant(id=tenant_canceled, name="已退订租户", slug=uuid.uuid4().hex[:10]),
                ]
            )
            session.add_all(
                [
                    Merchant(id=m_active, name="一号菜摊", tenant_id=tenant_active),
                    Merchant(id=m_canceled, name="二号果摊", tenant_id=tenant_canceled),
                ]
            )
            session.add_all(
                [
                    Subscription(
                        tenant_id=tenant_active,
                        plan_id=plan_id,
                        status="canceled",
                        billing_cycle="monthly",
                    ),
                    Subscription(
                        tenant_id=tenant_active,
                        plan_id=plan_id,
                        status="expired",
                        billing_cycle="monthly",
                    ),
                    Subscription(
                        tenant_id=tenant_active,
                        plan_id=plan_id,
                        status="active",
                        billing_cycle="monthly",
                    ),
                    Subscription(
                        tenant_id=tenant_canceled,
                        plan_id=plan_id,
                        status="canceled",
                        billing_cycle="monthly",
                    ),
                ]
            )
            await session.commit()

        resp = await client.get("/api/admin/stalls", headers=super_admin_headers)
        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]

        active_rows = [item for item in items if item["id"] == str(m_active)]
        canceled_rows = [item for item in items if item["id"] == str(m_canceled)]
        assert len(active_rows) == 1
        assert active_rows[0]["subscription_status"] == "active"
        assert active_rows[0]["plan_name"] == "摊位套餐"
        assert len(canceled_rows) == 1
        assert canceled_rows[0]["subscription_status"] is None

    async def test_like_wildcards_escaped_in_tenants_devices_and_export(
        self, client, db_session, super_admin_headers
    ):
        """BE-017: search 中的 % 和 _ 必须转义，不能作为通配符绕过筛选。"""
        t_pct = uuid.uuid4()
        t_plain = uuid.uuid4()
        m_pct = uuid.uuid4()
        m_plain = uuid.uuid4()
        async with db_session() as session:
            session.add_all(
                [
                    Tenant(id=t_pct, name="100%纯鲜菜摊", slug=f"pct-{uuid.uuid4().hex[:6]}"),
                    Tenant(id=t_plain, name="普通果蔬店", slug=f"plain-{uuid.uuid4().hex[:6]}"),
                ]
            )
            session.add_all(
                [
                    Merchant(id=m_pct, name="百分百商户", tenant_id=t_pct),
                    Merchant(id=m_plain, name="普通商户", tenant_id=t_plain),
                ]
            )
            session.add_all(
                [
                    Device(
                        merchant_id=m_pct,
                        device_type="camera",
                        device_name="cam_50%_lens",
                        is_active=True,
                    ),
                    Device(
                        merchant_id=m_plain,
                        device_type="camera",
                        device_name="cam-plain",
                        is_active=True,
                    ),
                ]
            )
            await session.commit()

        tenants_resp = await client.get(
            "/api/admin/tenants",
            headers=super_admin_headers,
            params={"search": "%"},
        )
        assert tenants_resp.status_code == 200, tenants_resp.text
        tenant_names = [t["name"] for t in tenants_resp.json()["items"]]
        assert tenant_names == ["100%纯鲜菜摊"]

        devices_resp = await client.get(
            "/api/admin/devices",
            headers=super_admin_headers,
            params={"search": "%"},
        )
        assert devices_resp.status_code == 200, devices_resp.text
        device_names = [d["device_name"] for d in devices_resp.json()["items"]]
        assert device_names == ["cam_50%_lens"]

        export_resp = await client.post(
            "/api/admin/export/tenants/batch",
            headers=super_admin_headers,
            json={"search": "%"},
        )
        assert export_resp.status_code == 200, export_resp.text
        csv_text = export_resp.text
        assert "100%纯鲜菜摊" in csv_text
        assert "普通果蔬店" not in csv_text

    async def test_admin_list_inspections_rejects_invalid_market_id(
        self, client, super_admin_headers
    ):
        """BE-027: market_id 非法 UUID 返回 400 而非 500。"""
        resp = await client.get(
            "/api/admin/market-ops/inspections",
            headers=super_admin_headers,
            params={"market_id": "not-a-valid-uuid"},
        )
        assert resp.status_code == 400

    async def test_plan_create_and_update_reject_negative_values(
        self, client, db_session, super_admin_headers
    ):
        """BE-027: PlanCreate/PlanUpdate 的价格和配额字段不允许负数。"""
        for field in (
            "price_monthly",
            "price_yearly",
            "max_merchants",
            "max_api_calls_monthly",
            "max_storage_mb",
        ):
            payload = {"code": f"neg-{uuid.uuid4().hex[:6]}", "name": "非法套餐", field: -1}
            resp = await client.post("/api/admin/plans", headers=super_admin_headers, json=payload)
            assert resp.status_code == 422, f"create {field}=-1 should return 422"

        plan_id = uuid.uuid4()
        async with db_session() as session:
            session.add(Plan(id=plan_id, code=f"ok-{uuid.uuid4().hex[:6]}", name="合法套餐"))
            await session.commit()

        for field in ("price_monthly", "max_storage_mb"):
            resp = await client.put(
                f"/api/admin/plans/{plan_id}",
                headers=super_admin_headers,
                json={field: -10},
            )
            assert resp.status_code == 422, f"update {field}=-10 should return 422"


@pytest.mark.asyncio
class TestBE024SubscriptionTransitionAndLock:
    async def test_activate_subscription_validates_tenant_transition(
        self, client, db_session, super_admin_headers
    ):
        """BE-024: activate_subscription 更新租户状态前校验 validate_tenant_transition。"""
        plan_id = uuid.uuid4()
        t_trial = uuid.uuid4()
        t_invalid = uuid.uuid4()
        sub_ok = uuid.uuid4()
        sub_bad = uuid.uuid4()
        async with db_session() as session:
            session.add(Plan(id=plan_id, code=f"sub-{uuid.uuid4().hex[:6]}", name="订阅测试套餐"))
            session.add_all(
                [
                    Tenant(
                        id=t_trial,
                        name="试用租户",
                        slug=uuid.uuid4().hex[:10],
                        status="trial",
                    ),
                    Tenant(
                        id=t_invalid,
                        name="非法状态租户",
                        slug=uuid.uuid4().hex[:10],
                        status="archived_invalid",
                    ),
                ]
            )
            session.add_all(
                [
                    Subscription(
                        id=sub_ok,
                        tenant_id=t_trial,
                        plan_id=plan_id,
                        status="trialing",
                        billing_cycle="monthly",
                    ),
                    Subscription(
                        id=sub_bad,
                        tenant_id=t_invalid,
                        plan_id=plan_id,
                        status="trialing",
                        billing_cycle="monthly",
                    ),
                ]
            )
            await session.commit()

        ok_resp = await client.post(
            f"/api/admin/subscriptions/{sub_ok}/activate",
            headers=super_admin_headers,
        )
        assert ok_resp.status_code == 200, ok_resp.text

        bad_resp = await client.post(
            f"/api/admin/subscriptions/{sub_bad}/activate",
            headers=super_admin_headers,
        )
        assert bad_resp.status_code == 409, bad_resp.text


def test_anomaly_detector_uses_cst_today(monkeypatch):
    """BE-028: AnomalyDetector 信号日期统一使用 cst_today()。"""
    fake_day = date(2026, 11, 2)
    monkeypatch.setattr(anomaly_mod, "cst_today", lambda: fake_day)
    detector = anomaly_mod.AnomalyDetector()

    signals = detector.detect([10.0, 10.0, 10.0, 10.0, 10.0], 200.0, "白菜")
    assert signals and all(s.date == "2026-11-02" for s in signals)

    stockout = detector.check_stockout_risk(1.0, [10.0, 10.0, 10.0])
    assert stockout is not None and stockout.date == "2026-11-02"

    overstock = detector.check_overstock(500.0, [10.0, 10.0, 10.0])
    assert overstock is not None and overstock.date == "2026-11-02"

    report = detector.full_report([10.0, 10.0, 10.0, 10.0, 10.0], 200.0, "白菜")
    assert report.signals and all(s.date == "2026-11-02" for s in report.signals)


@pytest.mark.asyncio
class TestBE028CstTimezoneUnification:
    async def test_invoice_no_prefix_uses_cst_month_boundary(self, db_session, monkeypatch):
        """BE-028: UTC 月末 16:30 (= CST 次月 1 日 00:30) 发号归入 CST 次月。"""
        utc_boundary_aware = datetime(2026, 8, 31, 16, 30, tzinfo=UTC)
        utc_boundary_naive = datetime(2026, 8, 31, 16, 30)
        assert invoice_no_prefix(utc_boundary_aware) == "INV-202609-"
        assert invoice_no_prefix(utc_boundary_naive) == "INV-202609-"

        async with db_session() as session:
            no = await next_invoice_no(session, now=utc_boundary_aware)
            assert no == "INV-202609-0001"

        monkeypatch.setattr("app.core.invoicing.cst_today", lambda: date(2027, 2, 1))
        async with db_session() as session:
            no_default = await next_invoice_no(session)
            assert no_default == "INV-202702-0001"

    async def test_alipay_bill_download_uses_cst_timestamp(self, tmp_path, monkeypatch):
        """BE-028: 支付宝账单请求 timestamp 使用 CST 时间。"""
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_path = tmp_path / "alipay.pem"
        pem_path.write_bytes(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        fake_cst = datetime(2026, 9, 1, 0, 15, 30, tzinfo=CST)
        monkeypatch.setattr(bill_download_mod, "cst_now", lambda: fake_cst)

        captured_params: dict[str, str] = {}

        async def _fake_post(url, data):
            captured_params.update(data)
            return httpx.Response(
                200,
                json={
                    "alipay_data_dataservice_bill_downloadurl_query_response": {
                        "code": "10000",
                        "bill_download_url": "https://dwbillcenter.alipay.com/bill.csv",
                    }
                },
            )

        async def _fake_get(url):
            return httpx.Response(200, content=b"trade_no,amount\n1,10.00\n")

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post.side_effect = _fake_post
        mock_client.get.side_effect = _fake_get

        cfg = Settings(
            alipay_app_id="2021000000000001",
            alipay_private_key_path=str(pem_path),
            alipay_gateway="https://openapi.alipay.com/gateway.do",
        )
        content = await bill_download_mod.download_alipay_bill(
            date(2026, 8, 31),
            config=cfg,
            client=mock_client,
        )
        assert b"trade_no" in content
        assert captured_params["timestamp"] == "2026-09-01 00:15:30"

    async def test_admin_dashboard_and_monitoring_use_cst_today(
        self, client, db_session, super_admin_headers, monkeypatch
    ):
        """BE-028: dashboard 与 monitoring/overview 使用 cst_today() 查当日用量。"""
        fake_cst_day = date(2026, 10, 15)
        monkeypatch.setattr(admin_dashboard_mod, "cst_today", lambda: fake_cst_day)
        monkeypatch.setattr(admin_operations_mod, "cst_today", lambda: fake_cst_day)

        tenant_id = uuid.uuid4()
        async with db_session() as session:
            session.add(Tenant(id=tenant_id, name="时区看板租户", slug=uuid.uuid4().hex[:10]))
            session.add(
                UsageRecord(
                    tenant_id=tenant_id,
                    metric="api_calls",
                    recorded_date=fake_cst_day.isoformat(),
                    value=42,
                )
            )
            await session.commit()

        dash = await client.get("/api/admin/dashboard", headers=super_admin_headers)
        assert dash.status_code == 200, dash.text
        assert dash.json()["today_api_calls"] == 42

        analytics = await client.get(
            "/api/admin/dashboard/analytics",
            headers=super_admin_headers,
            params={"days": 7},
        )
        assert analytics.status_code == 200, analytics.text
        assert analytics.json()["month_api_calls"] == 42
        assert analytics.json()["trend"][-1]["date"] == fake_cst_day.isoformat()
        assert analytics.json()["trend"][-1]["api_calls"] == 42

        mon = await client.get(
            "/api/admin/monitoring/overview",
            headers=super_admin_headers,
            params={"days": 1},
        )
        assert mon.status_code == 200, mon.text
        assert mon.json()["today_requests"] == 42
        assert mon.json()["trend"][-1]["date"] == fake_cst_day.isoformat()


@pytest.mark.asyncio
class TestBE036ProductRankingSpecIsolation:
    async def test_product_ranking_scopes_product_specification_by_merchant(
        self, client, db_session
    ):
        """BE-036: product_ranking 回查 ProductSpecification 必须限定 merchant_id。"""
        own_merchant_id = uuid.UUID(TEST_MERCHANT_ID)
        other_merchant_id = uuid.uuid4()
        own_sku_id = uuid.uuid4()
        other_sku_id = uuid.uuid4()
        own_spec_id = uuid.uuid4()
        other_spec_id = uuid.uuid4()

        async with db_session() as session:
            session.add(Merchant(id=other_merchant_id, name="隔壁租户摊位", business_type="蔬菜"))
            session.add_all(
                [
                    ProductSKU(id=own_sku_id, merchant_id=own_merchant_id, name="白菜"),
                    ProductSKU(id=other_sku_id, merchant_id=other_merchant_id, name="白菜"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ProductSpecification(
                        id=own_spec_id,
                        merchant_id=own_merchant_id,
                        sku_id=own_sku_id,
                        name="本商户精品装",
                        price_delta=Decimal("1.00"),
                    ),
                    ProductSpecification(
                        id=other_spec_id,
                        merchant_id=other_merchant_id,
                        sku_id=other_sku_id,
                        name="跨商户机密规格名",
                        price_delta=Decimal("2.00"),
                    ),
                ]
            )
            now = utc_now() - timedelta(minutes=5)
            session.add_all(
                [
                    InventoryRecord(
                        merchant_id=own_merchant_id,
                        product_id=1,
                        sku_id=own_sku_id,
                        specification_id=own_spec_id,
                        event_type="sale",
                        quantity=Decimal("-2"),
                        unit="斤",
                        unit_price=Decimal("5.00"),
                        total_amount=Decimal("10.00"),
                        event_time=now,
                    ),
                    InventoryRecord(
                        merchant_id=own_merchant_id,
                        product_id=1,
                        sku_id=own_sku_id,
                        specification_id=other_spec_id,
                        event_type="sale",
                        quantity=Decimal("-1"),
                        unit="斤",
                        unit_price=Decimal("8.00"),
                        total_amount=Decimal("8.00"),
                        event_time=now,
                    ),
                ]
            )
            await session.commit()

        resp = await client.get("/api/v1/reports/product-ranking", params={"days": 7})
        assert resp.status_code == 200, resp.text
        ranking = resp.json()["data"]
        assert len(ranking) == 1
        spec_names = {s["spec_id"]: s["spec_name"] for s in ranking[0]["spec_stats"]}
        assert spec_names[str(own_spec_id)] == "本商户精品装"
        assert spec_names[str(other_spec_id)] == "已停用规格"
        assert "跨商户机密规格名" not in spec_names.values()
