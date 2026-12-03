"""Regression tests for M2-A1 PG dialect & core infrastructure fixes.

Covers bug groups:
- BE-001: cast(func.max(cast(sku_id, String)), Uuid) in inventory, insights, reports
- BE-002: GROUP BY event_type in POS daily-settlement channel query
- BE-003: Naive UTC datetimes in edge, admin auth/subscriptions/tenants
- BE-004: Naive UTC datetime comparison in /api/admin/notifications/stats
- BE-005: CST day CASE bucketing & merchant_ids empty check in /api/admin/tenants/{id}/ai-usage
- BE-006: select(literal(1)) in health_monitor.get_db_connectivity
- BE-009: DeadLetterEvent "failed" (canonical) + "permanent_failure" (alias) in health_monitor
- BE-015: CSV formula injection (\t/\r/\n/leading whitespace) & quoted Content-Disposition
- BE-016: Bounded MemoryBackend & llm_parser guard dicts, dynamic env config, atomic Redis Lua
- BE-018: IdempotencyMiddleware structured 409 on _SENSITIVE_NO_BODY_PATHS replay (never null)
- BE-029: Live Merchant count for "merchant_count" & explicit "ai_ask" quota policy
- BE-031: Configurable audit_archive_dir, batch loop + cap, PG SKIP LOCKED & SQLite lock
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import String, Uuid, cast, func, select
from sqlalchemy.dialects import postgresql
from starlette.requests import Request as StarletteRequest
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.core import rate_limiter as rl
from app.core.admin_security import create_admin_token, hash_password
from app.core.error_codes import ErrorCode
from app.core.export import _sanitize_cell, export_csv, export_csv_response
from app.core.health_monitor import (
    build_health_report,
    get_db_connectivity,
    get_sync_dead_letter_count,
)
from app.core.quota import check_quota, get_all_quotas, get_current_usage, get_quota_limit
from app.core.timezone import cst_day_bounds_utc, cst_today, utc_now
from app.models.admin_audit import AdminAuditLog
from app.models.ai_action import AIAction
from app.models.catalog import ProductSKU
from app.models.dead_letter import DeadLetterEvent
from app.models.edge_event import EdgeEvent
from app.models.idempotency import IdempotencyRecord
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.push import NotificationLog
from app.models.saas import Plan, PlatformAdmin, Subscription, Tenant
from app.models.voice import VoiceLog
from app.routers.admin.tenants import _cst_day_bucket
from app.services import llm_parser
from app.services.audit_archiver import archive_old_audit_logs


@pytest_asyncio.fixture
async def admin_headers(db_session):
    admin_id = uuid.uuid4()
    async with db_session() as session:
        session.add(
            PlatformAdmin(
                id=admin_id,
                email="m2a1-admin@example.com",
                password_hash=hash_password("Str0ng!Pass1"),
                name="M2A1测试超管",
                role="super_admin",
                is_active=True,
            )
        )
        await session.commit()
    token = create_admin_token(admin_id, role="super_admin")
    return {"Authorization": f"Bearer {token}"}


class _FakeAsyncRedis:
    """In-process async Redis stub executing rate_limiter Lua contracts."""

    def __init__(self):
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.eval_calls: list[tuple] = []

    def _prune_kv(self, key: str, now: float) -> str | None:
        entry = self.kv.get(key)
        if entry is None:
            return None
        val, exp = entry
        if exp is not None and now >= exp:
            del self.kv[key]
            return None
        return val

    async def get(self, key: str) -> str | None:
        return self._prune_kv(key, time.time())

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
            if key in self.zsets:
                del self.zsets[key]
                removed += 1
        return removed

    async def zremrangebyscore(self, key: str, min_score, max_score) -> int:
        zset = self.zsets.get(key, {})
        low = float("-inf") if min_score == "-inf" else float(min_score)
        high = float(max_score)
        to_del = [m for m, s in zset.items() if low <= s <= high]
        for m in to_del:
            del zset[m]
        return len(to_del)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def eval(self, script: str, numkeys: int, *keys_and_args):
        self.eval_calls.append((script, numkeys, keys_and_args))
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]

        if "WITHSCORES" in script:
            data_key = keys[0]
            now = float(args[0])
            window = float(args[1])
            max_count = int(args[2])
            member = str(args[3])
            await self.zremrangebyscore(data_key, "-inf", now - window)
            zset = self.zsets.setdefault(data_key, {})
            count = len(zset)
            if count >= max_count:
                oldest = sorted(zset.items(), key=lambda kv: (kv[1], kv[0]))[0]
                retry_after = max(1, int(window - (now - oldest[1])) + 1)
                return [0, retry_after]
            zset[member] = now
            return [1, count + 1]

        if "return count" in script:
            lock_key, data_key = keys[0], keys[1]
            now = float(args[0])
            window = float(args[1])
            max_attempts = int(args[2])
            lock_sec = float(args[3])
            member = str(args[4])
            await self.zremrangebyscore(data_key, "-inf", now - window)
            zset = self.zsets.setdefault(data_key, {})
            zset[member] = now
            count = len(zset)
            if count >= max_attempts:
                self.kv[lock_key] = (str(now + lock_sec), now + lock_sec)
            return count

        lock_key, data_key = keys[0], keys[1]
        now = float(args[0])
        window = float(args[1])
        max_attempts = int(args[2])
        lock_sec = float(args[3])
        lock_until = self._prune_kv(lock_key, now)
        if lock_until is not None and float(lock_until) > now:
            return [1, int(float(lock_until) - now)]
        await self.zremrangebyscore(data_key, "-inf", now - window)
        count = await self.zcard(data_key)
        if count >= max_attempts:
            self.kv[lock_key] = (str(now + lock_sec), now + lock_sec)
            return [2, int(lock_sec)]
        return [0, 0]


# ---------------------------------------------------------------------------
# BE-001: max(uuid) replaced with cast(func.max(cast(sku_id, String)), Uuid)
# ---------------------------------------------------------------------------


class TestBE001MaxUuidCast:
    def test_pg_dialect_sql_uses_varchar_max_uuid_cast(self):
        stmt = select(
            InventoryRecord.product_id,
            cast(func.max(cast(InventoryRecord.sku_id, String)), Uuid).label("sku_id"),
        ).group_by(InventoryRecord.product_id)
        compiled = str(stmt.compile(dialect=postgresql.dialect()))
        assert "CAST(max(CAST(inventory_records.sku_id AS VARCHAR)) AS UUID)" in compiled

    async def test_mixed_null_and_uuid_sku_aggregates_cleanly_across_endpoints(
        self, client, db_session
    ):
        merchant_id = uuid.UUID(TEST_MERCHANT_ID)
        sku_id = uuid.uuid4()
        today_start, _ = cst_day_bounds_utc(cst_today())
        now = today_start + timedelta(hours=2)
        yesterday_sale_at = today_start - timedelta(hours=2)

        async with db_session() as session:
            session.add(
                ProductSKU(
                    id=sku_id,
                    merchant_id=merchant_id,
                    name="精品大白菜",
                    canonical_unit="斤",
                    default_sale_price=Decimal("4.50"),
                )
            )
            session.add_all(
                [
                    InventoryRecord(
                        merchant_id=merchant_id,
                        product_id=1,
                        sku_id=None,
                        quantity=Decimal("10.00"),
                        unit="斤",
                        unit_cost=Decimal("2.00"),
                        total_amount=Decimal("20.00"),
                        event_type="purchase",
                        event_time=now,
                        source="pos",
                    ),
                    InventoryRecord(
                        merchant_id=merchant_id,
                        product_id=1,
                        sku_id=sku_id,
                        quantity=Decimal("5.00"),
                        unit="斤",
                        unit_cost=Decimal("2.50"),
                        total_amount=Decimal("12.50"),
                        event_type="purchase",
                        event_time=now,
                        source="pos",
                    ),
                    InventoryRecord(
                        merchant_id=merchant_id,
                        product_id=1,
                        sku_id=sku_id,
                        quantity=Decimal("-3.00"),
                        unit="斤",
                        unit_price=Decimal("4.50"),
                        total_amount=Decimal("13.50"),
                        event_type="sale",
                        event_time=yesterday_sale_at,
                        source="pos",
                    ),
                ]
            )
            await session.commit()

        inv_resp = await client.get("/api/v1/inventory/current")
        assert inv_resp.status_code == 200, inv_resp.text
        inv_items = inv_resp.json()["data"]
        assert len(inv_items) == 1
        assert inv_items[0]["sku_id"] == str(sku_id)
        assert inv_items[0]["sku_name"] == "精品大白菜"

        pricing_resp = await client.get("/api/v1/insights/pricing-suggestions")
        assert pricing_resp.status_code == 200, pricing_resp.text
        suggestions = pricing_resp.json()["data"]["suggestions"]
        assert len(suggestions) == 1
        assert suggestions[0]["sku_id"] == str(sku_id)

        nv_resp = await client.get("/api/v1/insights/newsvendor-suggestions")
        assert nv_resp.status_code == 200, nv_resp.text
        assert len(nv_resp.json()["data"]["suggestions"]) == 1

        report_resp = await client.get("/api/v1/reports/daily")
        assert report_resp.status_code == 200, report_resp.text
        slow_moving = report_resp.json()["data"]["slow_moving"]
        assert len(slow_moving) == 1
        assert slow_moving[0]["sku_id"] == str(sku_id)
        assert slow_moving[0]["product_name"] == "精品大白菜"


# ---------------------------------------------------------------------------
# BE-002: POS daily-settlement channel query GROUP BY event_type
# ---------------------------------------------------------------------------


class TestBE002PosSettlementChannelGroupBy:
    def test_pg_dialect_channel_query_has_group_by(self):
        stmt = (
            select(
                InventoryRecord.event_type,
                func.coalesce(func.sum(InventoryRecord.total_amount), Decimal("0")),
            )
            .where(InventoryRecord.event_type.in_(("sale", "refund")))
            .group_by(InventoryRecord.event_type)
        )
        compiled = str(stmt.compile(dialect=postgresql.dialect()))
        assert "GROUP BY inventory_records.event_type" in compiled

    async def test_simultaneous_voice_sale_and_refund_settlement_accuracy(
        self, client, db_session
    ):
        merchant_id = uuid.UUID(TEST_MERCHANT_ID)
        today = cst_today()
        day_start, _ = cst_day_bounds_utc(today)
        event_at = day_start + timedelta(hours=2)

        async with db_session() as session:
            session.add_all(
                [
                    InventoryRecord(
                        merchant_id=merchant_id,
                        product_id=1,
                        quantity=Decimal("-10.00"),
                        unit="斤",
                        unit_price=Decimal("3.00"),
                        total_amount=Decimal("30.00"),
                        event_type="sale",
                        event_time=event_at,
                        source="voice",
                    ),
                    InventoryRecord(
                        merchant_id=merchant_id,
                        product_id=1,
                        quantity=Decimal("2.00"),
                        unit="斤",
                        unit_price=Decimal("5.00"),
                        total_amount=Decimal("10.00"),
                        event_type="refund",
                        event_time=event_at + timedelta(minutes=10),
                        source="offline",
                    ),
                ]
            )
            await session.commit()

        resp = await client.get(f"/api/v1/pos/daily-settlement/{today.isoformat()}")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total_sales"] == pytest.approx(20.0)
        assert data["refunds_total"] == pytest.approx(10.0)
        assert data["cash_amount"] == pytest.approx(20.0)
        assert data["diff_amount"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# BE-003: Naive UTC datetimes in edge & admin auth/tenants/subscriptions
# ---------------------------------------------------------------------------


class TestBE003NaiveUtcDatetimeWrites:
    async def test_edge_ingest_parses_iso_to_naive_utc_and_rejects_invalid(
        self, client, db_session
    ):
        ok_cst = await client.post(
            "/api/v1/edge/ingest",
            json={
                "event_id": "evt-cst-001",
                "event_type": "weight",
                "weight_g": 500,
                "timestamp": "2026-11-19T08:30:00+08:00",
            },
        )
        assert ok_cst.status_code == 200, ok_cst.text

        ok_omitted = await client.post(
            "/api/v1/edge/ingest",
            json={"event_id": "evt-now-002", "event_type": "weight", "weight_g": 300},
        )
        assert ok_omitted.status_code == 200, ok_omitted.text

        bad = await client.post(
            "/api/v1/edge/ingest",
            json={
                "event_id": "evt-bad-003",
                "event_type": "weight",
                "timestamp": "not-a-timestamp",
            },
        )
        assert bad.status_code == 400

        async with db_session() as session:
            evt1 = await session.scalar(
                select(EdgeEvent).where(EdgeEvent.event_id == "evt-cst-001")
            )
            evt2 = await session.scalar(
                select(EdgeEvent).where(EdgeEvent.event_id == "evt-now-002")
            )
        assert evt1 is not None
        assert evt1.occurred_at == datetime(2026, 11, 19, 0, 30, 0)
        assert evt1.occurred_at.tzinfo is None
        assert evt2 is not None
        assert evt2.occurred_at.tzinfo is None

    async def test_admin_login_tenant_and_subscription_store_naive_datetimes(
        self, client, db_session, admin_headers
    ):
        login_resp = await client.post(
            "/api/admin/login",
            json={"email": "m2a1-admin@example.com", "password": "Str0ng!Pass1"},
        )
        assert login_resp.status_code == 200, login_resp.text

        plan_id = uuid.uuid4()
        async with db_session() as session:
            admin_row = await session.scalar(
                select(PlatformAdmin).where(PlatformAdmin.email == "m2a1-admin@example.com")
            )
            assert admin_row is not None and admin_row.last_login_at is not None
            assert admin_row.last_login_at.tzinfo is None

            session.add(
                Plan(
                    id=plan_id,
                    code="m2a1-pro",
                    name="M2A1专业版",
                    price_monthly=Decimal("99.00"),
                    price_yearly=Decimal("990.00"),
                    max_merchants=3,
                    max_api_calls_monthly=1000,
                    max_storage_mb=100,
                    is_active=True,
                )
            )
            await session.commit()

        onboard_resp = await client.post(
            "/api/admin/tenants",
            headers=admin_headers,
            json={
                "name": "测试租户A",
                "slug": "m2a1-tenant-a",
                "plan_id": str(plan_id),
                "merchant_name": "首店摊位",
                "trial_days": 14,
            },
        )
        assert onboard_resp.status_code == 201, onboard_resp.text
        onboard = onboard_resp.json()
        tenant_id = uuid.UUID(onboard["tenant_id"])
        sub_id = uuid.UUID(onboard["subscription_id"])

        risk_resp = await client.get(
            f"/api/admin/tenants/{tenant_id}/risk-audit", headers=admin_headers
        )
        assert risk_resp.status_code == 200, risk_resp.text

        act_resp = await client.post(
            f"/api/admin/subscriptions/{sub_id}/activate", headers=admin_headers
        )
        assert act_resp.status_code == 200, act_resp.text

        cancel_resp = await client.post(
            f"/api/admin/subscriptions/{sub_id}/cancel",
            headers=admin_headers,
            json={"reason": "test"},
        )
        assert cancel_resp.status_code == 200, cancel_resp.text

        async with db_session() as session:
            tenant = await session.get(Tenant, tenant_id)
            sub = await session.get(Subscription, sub_id)
        assert tenant is not None and tenant.trial_ends_at is not None
        assert tenant.trial_ends_at.tzinfo is None
        assert sub is not None
        assert sub.current_period_start is not None and sub.current_period_start.tzinfo is None
        assert sub.current_period_end is not None and sub.current_period_end.tzinfo is None
        assert sub.canceled_at is not None and sub.canceled_at.tzinfo is None


# ---------------------------------------------------------------------------
# BE-004: /api/admin/notifications/stats naive UTC datetime comparison
# ---------------------------------------------------------------------------


class TestBE004NotificationStatsNaiveDatetime:
    async def test_notification_stats_counts_7d_window_without_str_comparison(
        self, client, db_session, admin_headers
    ):
        merchant_id = uuid.UUID(TEST_MERCHANT_ID)
        now = utc_now()
        async with db_session() as session:
            session.add_all(
                [
                    NotificationLog(
                        merchant_id=merchant_id,
                        event_key="low_stock:白菜",
                        status="sent",
                        created_at=now - timedelta(days=1),
                    ),
                    NotificationLog(
                        merchant_id=merchant_id,
                        event_key="expiring_batch",
                        status="failed",
                        created_at=now - timedelta(days=2),
                    ),
                    NotificationLog(
                        merchant_id=merchant_id,
                        event_key="low_stock:土豆",
                        status="sent",
                        created_at=now - timedelta(days=10),
                    ),
                ]
            )
            await session.commit()

        resp = await client.get("/api/admin/notifications/stats", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["total"] == 2
        assert data["sent"] == 1
        assert data["delivery_rate"] == "50.0%"
        assert data["by_status"] == {"sent": 1, "failed": 1}


# ---------------------------------------------------------------------------
# BE-005: /api/admin/tenants/{id}/ai-usage CST day CASE bucketing
# ---------------------------------------------------------------------------


class TestBE005TenantAIUsageCstBuckets:
    def test_pg_dialect_cst_bucket_uses_case_without_func_date(self):
        today = date(2026, 11, 20)
        day_ends = [
            cst_day_bounds_utc(today - timedelta(days=29 - i))[1] for i in range(30)
        ]
        bucket = _cst_day_bucket(EdgeEvent.occurred_at, day_ends)
        compiled = str(select(bucket).compile(dialect=postgresql.dialect()))
        assert "CASE" in compiled
        assert "date(" not in compiled.lower()

    async def test_ai_usage_places_cst_midnight_events_in_today_bucket(
        self, client, db_session, admin_headers
    ):
        today = cst_today()
        today_start_utc, _ = cst_day_bounds_utc(today)
        # CST 00:30 today (= UTC 16:30 previous calendar day!)
        cst_early_morning_utc = today_start_utc + timedelta(minutes=30)

        tenant_id = uuid.uuid4()
        merchant_id = uuid.uuid4()
        empty_tenant_id = uuid.uuid4()

        async with db_session() as session:
            session.add_all(
                [
                    Tenant(id=tenant_id, name="AI用量租户", slug="ai-usage-cst"),
                    Tenant(id=empty_tenant_id, name="空租户", slug="ai-usage-empty"),
                    Merchant(id=merchant_id, name="AI商户", tenant_id=tenant_id),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    EdgeEvent(
                        event_id="vis-cst-1",
                        merchant_id=merchant_id,
                        tenant_id=tenant_id,
                        event_type="vision",
                        occurred_at=cst_early_morning_utc,
                    ),
                    VoiceLog(
                        merchant_id=merchant_id,
                        asr_text="白菜十斤",
                        created_at=cst_early_morning_utc,
                    ),
                    AIAction(
                        merchant_id=merchant_id,
                        action_type="clearance",
                        title="临期清货",
                        created_at=cst_early_morning_utc,
                    ),
                ]
            )
            await session.commit()

        resp = await client.get(
            f"/api/admin/tenants/{tenant_id}/ai-usage", headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert len(payload["dates"]) == 30
        assert payload["dates"][-1] == today.isoformat()
        assert payload["vision_counts"][-1] == 1
        assert payload["voice_counts"][-1] == 1
        assert payload["advice_counts"][-1] == 1

        empty_resp = await client.get(
            f"/api/admin/tenants/{empty_tenant_id}/ai-usage", headers=admin_headers
        )
        assert empty_resp.status_code == 200
        assert empty_resp.json()["vision_counts"] == [0] * 30


# ---------------------------------------------------------------------------
# BE-006 & BE-009: DB connectivity probe & dead-letter status vocabulary
# ---------------------------------------------------------------------------


class TestBE006AndBE009HealthMonitorAndDeadLetters:
    async def test_db_connectivity_and_monitoring_overview_healthy_db(
        self, client, db_session, admin_headers
    ):
        async with db_session() as session:
            assert await get_db_connectivity(session) is True

        resp = await client.get("/api/admin/monitoring/overview", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        db_check = next(c for c in body["checks"] if c["key"] == "database")
        assert db_check["status"] == "normal"
        assert body["health_score"] >= 85

    async def test_dead_letter_counts_failed_and_legacy_alias_excludes_resolved(
        self, db_session
    ):
        merchant_id = uuid.UUID(TEST_MERCHANT_ID)
        async with db_session() as session:
            for st in ("pending", "retrying", "failed", "permanent_failure", "resolved"):
                session.add(
                    DeadLetterEvent(
                        merchant_id=merchant_id,
                        event_type="sale",
                        payload={"qty": 1},
                        error_message="err",
                        status=st,
                    )
                )
            await session.commit()

            count = await get_sync_dead_letter_count(session)
            assert count == 4
            report = await build_health_report(session)
            assert report["checks"]["database"] == "ok"
            assert report["checks"]["dead_letters"] == 4
            assert report["status"] == "degraded"


# ---------------------------------------------------------------------------
# BE-015: CSV formula injection & quoted Content-Disposition
# ---------------------------------------------------------------------------


class TestBE015CsvExportSanitization:
    def test_sanitize_cell_blocks_tabs_newlines_whitespace_formula_and_allows_numbers(self):
        assert _sanitize_cell("=CMD()") == "'=CMD()"
        assert _sanitize_cell("+1+1") == "'+1+1"
        assert _sanitize_cell("-SUM(1,1)") == "'-SUM(1,1)"
        assert _sanitize_cell("@SUM(1,1)") == "'@SUM(1,1)"
        assert _sanitize_cell("\t=1+1") == "'\t=1+1"
        assert _sanitize_cell("\r+1+1") == "'\r+1+1"
        assert _sanitize_cell("\n@SUM(1,1)") == "'\n@SUM(1,1)"
        assert _sanitize_cell("  =CMD()") == "'  =CMD()"
        assert _sanitize_cell(-12.5) == "-12.5"
        assert _sanitize_cell(Decimal("-99.95")) == "-99.95"
        assert _sanitize_cell(42) == "42"
        assert _sanitize_cell(None) == ""

        csv_text = export_csv([{"col": "\t=1+1", "amt": Decimal("-12.50")}])
        assert "'\t=1+1" in csv_text
        assert "-12.50" in csv_text

    def test_export_csv_response_quotes_and_sanitizes_filename(self):
        resp = export_csv_response([{"a": "1"}], filename='bad"\r\n/\\name')
        cd = resp.headers["content-disposition"]
        assert "\r" not in cd and "\n" not in cd
        assert cd == 'attachment; filename="bad_name.csv"'

        clean_resp = export_csv_response([{"a": "1"}], filename="tenants")
        assert clean_resp.headers["content-disposition"] == 'attachment; filename="tenants.csv"'


# ---------------------------------------------------------------------------
# BE-016: Bounded MemoryBackend, dynamic env config, Redis Lua, llm_parser bounds
# ---------------------------------------------------------------------------


class TestBE016RateLimiterAndLlmGuard:
    async def test_memory_backend_bounded_lru_and_ttl_eviction(self):
        backend = rl.MemoryBackend(max_keys=3)
        await backend.record("k1", max_attempts=5, window=60, lock=60)
        await backend.record("k2", max_attempts=5, window=60, lock=60)
        await backend.record("k3", max_attempts=5, window=60, lock=60)
        assert len(backend._attempts) == 3

        # Touch k1 so k2 becomes LRU, then insert k4 -> k2 evicted
        await backend.record("k1", max_attempts=5, window=60, lock=60)
        await backend.record("k4", max_attempts=5, window=60, lock=60)
        assert len(backend._attempts) == 3
        assert "k2" not in backend._attempts
        assert {"k1", "k3", "k4"} == set(backend._attempts.keys())

        # Expired key k3 swept before evicting active k1/k4
        backend._attempts["k3"] = [time.time() - 120]
        backend._attempt_expires_at["k3"] = time.time() - 60
        await backend.record("k5", max_attempts=5, window=60, lock=60)
        assert "k3" not in backend._attempts
        assert {"k1", "k4", "k5"} == set(backend._attempts.keys())

    def test_dynamic_env_resolution_for_backend_and_trusted_proxies(self, monkeypatch):
        rl._backend = None
        monkeypatch.setenv("RATE_LIMIT_BACKEND", "redis")
        monkeypatch.setenv("RATE_LIMIT_REDIS_URL", "redis://localhost:6380/5")
        backend = rl._get_backend()
        assert isinstance(backend, rl.RedisBackend)
        rl._backend = None

        monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.1")
        req = StarletteRequest(
            {
                "type": "http",
                "headers": [(b"x-forwarded-for", b"203.0.113.99, 10.0.0.1")],
                "client": ("10.0.0.1", 12345),
            }
        )
        assert rl._get_client_ip(req) == "203.0.113.99"

    async def test_redis_backend_atomic_lua_unique_members_and_withscores(self, monkeypatch):
        fake_redis = _FakeAsyncRedis()
        backend = rl.RedisBackend("redis://localhost:6379/0")
        backend._client = fake_redis

        # Force identical timestamp across concurrent hits: unique UUID members must not collide
        monkeypatch.setattr(rl.time, "time", lambda: 1700000000.0)
        await asyncio.gather(*(backend.hit("ip:1", max_count=3, window=60) for _ in range(3)))
        assert await fake_redis.zcard("ratelimit:data:ip:1") == 3

        with pytest.raises(HTTPException) as exc_info:
            await backend.hit("ip:1", max_count=3, window=60)
        assert exc_info.value.status_code == 429

        # check + record Lua lock flow
        await backend.record("user:a", max_attempts=2, window=60, lock=300)
        await backend.check("user:a", max_attempts=2, window=60, lock=300)
        await backend.record("user:a", max_attempts=2, window=60, lock=300)
        with pytest.raises(HTTPException) as lock_exc:
            await backend.check("user:a", max_attempts=2, window=60, lock=300)
        assert lock_exc.value.status_code == 429
        assert len(fake_redis.eval_calls) >= 7

    def test_llm_parser_guard_dicts_are_bounded_and_purge_expired(self, monkeypatch):
        llm_parser._reset_guard()
        monkeypatch.setattr(llm_parser, "_MAX_GUARD_ENTRIES", 3)
        monkeypatch.setattr(settings, "llm_rate_limit_per_minute", 5, raising=False)
        monkeypatch.setattr(settings, "llm_breaker_fail_threshold", 2, raising=False)
        monkeypatch.setattr(settings, "llm_breaker_open_seconds", 60, raising=False)

        for mid in ("m1", "m2", "m3", "m4"):
            assert llm_parser._guard_admit(mid) is True
        assert len(llm_parser._GUARD_CALLS) == 3
        assert "m1" not in llm_parser._GUARD_CALLS

        for mid in ("f1", "f2", "f3", "f4"):
            llm_parser._guard_record_failure(mid)
            llm_parser._guard_record_failure(mid)
        assert len(llm_parser._GUARD_OPEN_UNTIL) == 3
        assert "f1" not in llm_parser._GUARD_OPEN_UNTIL

        # Expired open breaker entry is evicted on admit
        llm_parser._GUARD_OPEN_UNTIL["f2"] = time.monotonic() - 1
        assert llm_parser._guard_admit("f2") is True
        assert "f2" not in llm_parser._GUARD_OPEN_UNTIL
        llm_parser._reset_guard()


# ---------------------------------------------------------------------------
# BE-018: IdempotencyMiddleware structured 409 on sensitive path replay
# ---------------------------------------------------------------------------


class TestBE018IdempotencySensitiveReplay:
    async def test_sensitive_path_replay_returns_409_envelope_never_null(
        self, auth_client, db_session, monkeypatch
    ):
        async def fake_code2session(code: str) -> str:
            return "openid-be018-test"

        monkeypatch.setattr("app.routers.auth.wechat_code2session", fake_code2session)
        headers = {"Idempotency-Key": "be018-sensitive-key-01"}

        first = await auth_client.post(
            "/api/v1/auth/wechat-login", json={"code": "be018-code"}, headers=headers
        )
        assert first.status_code == 200, first.text
        assert first.json()["data"]["token"]

        async with db_session() as session:
            rec = await session.scalar(
                select(IdempotencyRecord).where(
                    IdempotencyRecord.idempotency_key == "be018-sensitive-key-01"
                )
            )
        assert rec is not None
        assert rec.response_body is None

        replay = await auth_client.post(
            "/api/v1/auth/wechat-login", json={"code": "be018-code"}, headers=headers
        )
        assert replay.status_code == 409, replay.text
        body = replay.json()
        assert body is not None
        assert body["code"] == ErrorCode.IDEMPOTENCY_CONFLICT
        assert body["message"]
        assert body["detail"]


# ---------------------------------------------------------------------------
# BE-029: Live merchant_count & explicit ai_ask quota policy
# ---------------------------------------------------------------------------


class TestBE029QuotaMerchantCountAndAiAsk:
    async def test_merchant_count_immune_to_month_rollover_and_ai_ask_policy(
        self, db_session, monkeypatch
    ):
        plan_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        unbound_tenant_id = uuid.uuid4()

        async with db_session() as session:
            session.add(
                Plan(
                    id=plan_id,
                    code="be029-plan",
                    name="BE029测试套餐",
                    price_monthly=Decimal("50.00"),
                    price_yearly=Decimal("500.00"),
                    max_merchants=3,
                    max_api_calls_monthly=500,
                    max_storage_mb=200,
                    features={"max_ai_asks_monthly": 25},
                    is_active=True,
                )
            )
            session.add_all(
                [
                    Tenant(id=tenant_id, name="配额租户", slug="be029-t1", plan_id=plan_id),
                    Tenant(id=unbound_tenant_id, name="无套餐租户", slug="be029-t2", plan_id=None),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Merchant(name="摊位1", tenant_id=tenant_id),
                    Merchant(name="摊位2", tenant_id=tenant_id),
                ]
            )
            await session.commit()

            # Simulate next month rollover: no UsageRecord exists in future month
            monkeypatch.setattr("app.core.quota.cst_today", lambda: date(2099, 12, 15))
            assert await get_current_usage(session, tenant_id, "merchant_count") == 2
            mc_quota = await check_quota(session, tenant_id, "merchant_count")
            assert mc_quota == {
                "metric": "merchant_count",
                "current": 2,
                "limit": 3,
                "remaining": 1,
                "exceeded": False,
            }

            # ai_ask uses plan.features override (25) when present
            assert await get_quota_limit(session, tenant_id, "ai_ask") == 25
            ai_quota = await check_quota(session, tenant_id, "ai_ask")
            assert ai_quota["limit"] == 25
            assert ai_quota["exceeded"] is False

            # Fallback to max_api_calls_monthly when features has no ai_ask override
            plan = await session.get(Plan, plan_id)
            assert plan is not None
            plan.features = None
            await session.commit()
            assert await get_quota_limit(session, tenant_id, "ai_ask") == 500

            # Fail-closed when tenant has no plan
            no_plan_ai = await check_quota(session, unbound_tenant_id, "ai_ask")
            assert no_plan_ai["limit"] == 0
            assert no_plan_ai["exceeded"] is True

            # get_all_quotas keeps the exact 3 canonical metrics
            all_quotas = await get_all_quotas(session, tenant_id)
            assert {q["metric"] for q in all_quotas} == {
                "api_calls",
                "storage_mb",
                "merchant_count",
            }


# ---------------------------------------------------------------------------
# BE-031: Audit archiver configurable dir, batch loop + cap, PG SKIP LOCKED & lock
# ---------------------------------------------------------------------------


class TestBE031AuditArchiver:
    def test_pg_dialect_stmt_compiles_for_update_skip_locked(self):
        stmt = (
            select(AdminAuditLog)
            .where(AdminAuditLog.created_at < utc_now())
            .order_by(AdminAuditLog.created_at.asc(), AdminAuditLog.id.asc())
            .limit(100)
            .with_for_update(skip_locked=True)
        )
        compiled = str(stmt.compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE SKIP LOCKED" in compiled

    async def test_batch_loop_cap_custom_dir_and_disabled_flag(
        self, db_session, monkeypatch, tmp_path
    ):
        custom_dir = tmp_path / "custom-archives"
        monkeypatch.setattr(settings, "audit_archive_dir", str(custom_dir))

        async with db_session() as session:
            for i in range(5):
                session.add(
                    AdminAuditLog(
                        admin_id="admin-batch",
                        admin_email="batch@example.com",
                        action="update",
                        resource_type="tenant",
                        resource_id=f"r-{i}",
                        created_at=utc_now() - timedelta(days=120 + i),
                    )
                )
            await session.commit()

        # Disabled flag short-circuits without creating directory
        monkeypatch.setattr(settings, "audit_archive_enabled", False)
        async with db_session() as session:
            disabled_res = await archive_old_audit_logs(session)
        assert disabled_res["archived"] == 0
        assert not custom_dir.exists()

        # Enabled: archive 4 of 5 rows across 2 batches (batch_size=2, max_rows=4)
        monkeypatch.setattr(settings, "audit_archive_enabled", True)
        async with db_session() as session:
            first = await archive_old_audit_logs(session, batch_size=2, max_rows=4)
        assert first["archived"] == 4
        assert first["batches"] == 2
        assert first["capped"] is True
        assert len(first["files"]) == 2
        for fpath in first["files"]:
            p = Path(fpath)
            assert p.exists()
            assert p.parent == custom_dir
            assert fpath.endswith(".jsonl.gz")

        # Second run archives the remaining 1 row
        async with db_session() as session:
            second = await archive_old_audit_logs(session, batch_size=2, max_rows=4)
        assert second["archived"] == 1
        assert second["capped"] is False

    async def test_concurrent_archive_runs_archive_each_row_once(
        self, db_session, monkeypatch, tmp_path
    ):
        custom_dir = tmp_path / "concurrent-archives"
        monkeypatch.setattr(settings, "audit_archive_dir", str(custom_dir))
        monkeypatch.setattr(settings, "audit_archive_enabled", True)

        seeded_ids: set[str] = set()
        async with db_session() as session:
            for i in range(6):
                row_id = uuid.uuid4()
                seeded_ids.add(str(row_id))
                session.add(
                    AdminAuditLog(
                        id=row_id,
                        admin_id="admin-conc",
                        admin_email="conc@example.com",
                        action="login",
                        resource_type="admin",
                        resource_id=f"a-{i}",
                        created_at=utc_now() - timedelta(days=100 + i),
                    )
                )
            await session.commit()

        async def _run_once():
            async with db_session() as s:
                return await archive_old_audit_logs(s, batch_size=2, max_rows=10)

        res_a, res_b = await asyncio.gather(_run_once(), _run_once())
        assert res_a["archived"] + res_b["archived"] == 6

        archived_ids: list[str] = []
        for gz_path in custom_dir.glob("*.jsonl.gz"):
            with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
                for line in fh.read().splitlines():
                    if line.strip():
                        archived_ids.append(json.loads(line)["id"])
        assert len(archived_ids) == 6
        assert set(archived_ids) == seeded_ids
