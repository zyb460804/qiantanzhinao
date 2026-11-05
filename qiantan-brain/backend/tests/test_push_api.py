"""订阅消息推送 API 集成测试 — 经营日报主动触达（PRD docs/prd-daily-report-push.md）.

覆盖：
  PUT  /api/v1/push/settings   开关持久化（R5，默认 true）
  POST /api/v1/push/consent    一次性订阅配额 +1 / 拒绝 declined
  GET  /api/v1/push/status     {enabled, quota_remaining, last_event_at}
  POST /api/v1/push/evaluate   R3 判定 + P1-2 频控 + 降级零外呼

判定用例直接种库存/销量/环境/批次数据（种法参考 tests/test_advice_api.py）。
微信凭证默认未配置 → send 侧降级为模拟成功，全程零外呼。
"""

import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import TEST_MERCHANT_ID

from app.config import settings
from app.core.timezone import CST, cst_today, utc_now
from app.models.batch import BatchLifecycle
from app.models.environment import EnvironmentRecord
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.preorder import Preorder
from app.models.push import NotificationLog, PushConsent


pytestmark = pytest.mark.asyncio


# ═══════════════════════════════════════════════════════════════
# 种子数据
# ═══════════════════════════════════════════════════════════════


def _cst_to_utc_naive(d, hhmm: time) -> datetime:
    """CST 业务时刻 → naive UTC（与全仓 event_time 列约定一致）。"""
    return datetime.combine(d, hhmm, tzinfo=CST).astimezone(UTC).replace(tzinfo=None)


async def _seed_low_stock(db_session, product_id: int = 1, daily_sale: float = 5.0):
    """种出「库存低于 1 天用量」：7 个 CST 业务日各卖 daily_sale 斤，仅补 3 斤。

    7 日日均 = daily_sale；当前库存 = 3 - 7×daily_sale < daily_sale → 告警。
    """
    mid = uuid.UUID(TEST_MERCHANT_ID)
    today = cst_today()
    async with db_session() as session:
        for offset in (6, 5, 4, 3, 2, 1, 0):
            session.add(
                InventoryRecord(
                    merchant_id=mid,
                    product_id=product_id,
                    quantity=Decimal(str(-daily_sale)),
                    unit="斤",
                    total_amount=Decimal(str(daily_sale * 1.5)),
                    event_type="sale",
                    event_time=_cst_to_utc_naive(today - timedelta(days=offset), time(10, 0)),
                )
            )
        session.add(
            InventoryRecord(
                merchant_id=mid,
                product_id=product_id,
                quantity=Decimal("3"),
                unit="斤",
                event_type="purchase",
                event_time=_cst_to_utc_naive(today, time(8, 0)),
            )
        )
        await session.commit()


async def _seed_rain_tomorrow(db_session, prob: str = "60.0"):
    """种明日降雨预报行（/env/forecast 落库口径：date=明日 CST 业务日）。"""
    async with db_session() as session:
        session.add(
            EnvironmentRecord(
                date=cst_today() + timedelta(days=1),
                city="上海",
                temp_high=Decimal("28.0"),
                temp_low=Decimal("18.0"),
                rainfall_prob=Decimal(prob),
            )
        )
        await session.commit()


async def _seed_expiring_batch(db_session):
    """种一个 12h 内到期的可售批次（count_expiring_batches 命中）。"""
    mid = uuid.UUID(TEST_MERCHANT_ID)
    now = utc_now()
    async with db_session() as session:
        session.add(
            BatchLifecycle(
                merchant_id=mid,
                product_id=3,
                batch_label="test-expiring",
                purchase_date=now - timedelta(hours=12),
                purchase_qty=Decimal("10"),
                remaining_qty=Decimal("10"),
                expiry_date=now + timedelta(hours=12),
                status="sellable",
            )
        )
        await session.commit()


async def _seed_preorder(db_session, pickup_offset_days: int = 0):
    """种一笔待取预订（offset 0=今日取 / 1=明日取）。"""
    mid = uuid.UUID(TEST_MERCHANT_ID)
    async with db_session() as session:
        session.add(
            Preorder(
                merchant_id=mid,
                customer_name="预订测试客",
                item_name="香菜",
                quantity=Decimal("2"),
                unit="斤",
                pickup_date=cst_today() + timedelta(days=pickup_offset_days),
            )
        )
        await session.commit()


async def _grant_quota(client, times: int = 1):
    """通过授权回执给测试商户充配额（每次允许 = 一次性订阅 +1）。"""
    for _ in range(times):
        resp = await client.post("/api/v1/push/consent", json={"accepted": True})
        assert resp.status_code == 200
    return resp.json()["data"]["quota_remaining"]


async def _notification_logs(db_session) -> list[NotificationLog]:
    async with db_session() as session:
        rows = await session.execute(
            select(NotificationLog).where(
                NotificationLog.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
            )
        )
        return list(rows.scalars().all())


# ═══════════════════════════════════════════════════════════════
# R5 提醒开关
# ═══════════════════════════════════════════════════════════════


class TestPushSettings:
    async def test_default_enabled_and_toggle_persisted(self, client, db_session):
        """默认开启；PUT 关闭/重开持久化到 Merchant.preferences["push_enabled"]。"""
        # 默认值：未写任何 preferences 时 status 显示 enabled=true
        resp = await client.get("/api/v1/push/status")
        assert resp.status_code == 200
        assert resp.json()["code"] == 0
        assert resp.json()["data"]["enabled"] is True

        # 关闭
        resp = await client.put("/api/v1/push/settings", json={"enabled": False})
        assert resp.status_code == 200
        assert resp.json()["data"]["enabled"] is False

        resp = await client.get("/api/v1/push/status")
        assert resp.json()["data"]["enabled"] is False

        # 持久化验证：直接查库
        async with db_session() as session:
            merchant = await session.get(Merchant, uuid.UUID(TEST_MERCHANT_ID))
            assert merchant.preferences["push_enabled"] is False

        # 重新打开
        resp = await client.put("/api/v1/push/settings", json={"enabled": True})
        assert resp.json()["data"]["enabled"] is True
        resp = await client.get("/api/v1/push/status")
        assert resp.json()["data"]["enabled"] is True


# ═══════════════════════════════════════════════════════════════
# R2 授权与一次性订阅配额
# ═══════════════════════════════════════════════════════════════


class TestPushConsent:
    async def test_accept_accumulates_quota(self, client):
        """每次「允许」= 一次性订阅配额 +1（微信一次性订阅机制）。"""
        resp = await client.post("/api/v1/push/consent", json={"accepted": True})
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["status"] == "granted"
        assert body["quota_remaining"] == 1
        assert body["last_subscribed_at"] is not None

        resp = await client.post("/api/v1/push/consent", json={"accepted": True})
        assert resp.json()["data"]["quota_remaining"] == 2
        assert resp.json()["data"]["status"] == "granted"

        # status 端点与授权账本一致
        resp = await client.get("/api/v1/push/status")
        assert resp.json()["data"]["quota_remaining"] == 2

    async def test_decline_marks_declined_keeps_quota(self, client, db_session):
        """「拒绝」→ status=declined（不再推送），已有配额不清零（可再授权续用）。"""
        await client.post("/api/v1/push/consent", json={"accepted": True})
        resp = await client.post("/api/v1/push/consent", json={"accepted": False})
        assert resp.json()["data"]["status"] == "declined"
        assert resp.json()["data"]["quota_remaining"] == 1

        async with db_session() as session:
            consent = (
                (
                    await session.execute(
                        select(PushConsent).where(
                            PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert consent.status == "declined"
            assert consent.quota_remaining == 1


# ═══════════════════════════════════════════════════════════════
# R3 判定 + P1-2 频控 + 降级
# ═══════════════════════════════════════════════════════════════


class TestPushEvaluate:
    async def test_low_stock_event_sent_with_quota(self, client, db_session):
        """库存低 + 有配额 + enabled → 产事件、写 sent 流水、扣减配额。"""
        await _seed_low_stock(db_session)
        quota = await _grant_quota(client, times=1)
        assert quota == 1

        resp = await client.post("/api/v1/push/evaluate")
        assert resp.status_code == 200
        data = resp.json()["data"]

        events = {e["key"]: e for e in data["events"]}
        assert "low_stock:白菜" in events
        assert events["low_stock:白菜"]["outcome"] == "sent"
        # 合规（PRD §9）：文案只含品类+方向性提示，不含数字
        assert events["low_stock:白菜"]["message"] == "白菜库存不足一天，建议尽快补货"
        assert not any(ch.isdigit() for e in data["events"] for ch in e["message"])

        logs = {row["event_key"]: row for row in data["log"]}
        assert logs["low_stock:白菜"]["status"] == "sent"
        assert "模拟下发" in logs["low_stock:白菜"]["detail"]  # 未配置凭证的降级标记

        # 落库验证 + 配额扣减（一次性订阅：下发成功 -1）
        rows = await _notification_logs(db_session)
        assert [r.status for r in rows] == ["sent"]
        async with db_session() as session:
            consent = (
                (
                    await session.execute(
                        select(PushConsent).where(
                            PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert consent.quota_remaining == 0

        # status 端点的 last_event_at 已有值
        resp = await client.get("/api/v1/push/status")
        assert resp.json()["data"]["last_event_at"] is not None

    async def test_preorder_pickup_event_today(self, client, db_session):
        """预订留货联动：今日待取 → preorder_pickup 事件，文案无数字（PRD §9）。"""
        from app.core.timezone import cst_today

        await _seed_preorder(db_session, pickup_offset_days=0)
        await _grant_quota(client, times=1)

        resp = await client.post("/api/v1/push/evaluate")
        assert resp.status_code == 200
        data = resp.json()["data"]
        events = {e["key"]: e for e in data["events"]}
        key = f"preorder_pickup:{cst_today().isoformat()}"
        assert key in events
        assert "今日" in events[key]["message"]
        assert "明日" not in events[key]["message"]
        assert events[key]["action"] == "查看预订留货"
        assert not any(ch.isdigit() for e in data["events"] for ch in e["message"])

    async def test_preorder_pickup_event_tomorrow(self, client, db_session):
        """无今日待取但有明日待取 → 提醒明日，key 仍锚今日（每日一次）。"""
        from app.core.timezone import cst_today

        await _seed_preorder(db_session, pickup_offset_days=1)
        await _grant_quota(client, times=1)

        resp = await client.post("/api/v1/push/evaluate")
        assert resp.status_code == 200
        data = resp.json()["data"]
        events = {e["key"]: e for e in data["events"]}
        key = f"preorder_pickup:{cst_today().isoformat()}"
        assert key in events
        assert "明日" in events[key]["message"]
        assert "今日" not in events[key]["message"]

    async def test_disabled_skipped(self, client, db_session):
        """R5：关闭开关后判定仍产事件，但下发记 skipped_disabled、不扣配额。"""
        await _seed_low_stock(db_session)
        await _grant_quota(client, times=1)
        await client.put("/api/v1/push/settings", json={"enabled": False})

        resp = await client.post("/api/v1/push/evaluate")
        data = resp.json()["data"]
        events = {e["key"]: e for e in data["events"]}
        assert events["low_stock:白菜"]["outcome"] == "skipped_disabled"

        logs = {row["event_key"]: row for row in data["log"]}
        assert logs["low_stock:白菜"]["status"] == "skipped_disabled"

        rows = await _notification_logs(db_session)
        assert [r.status for r in rows] == ["skipped_disabled"]
        async with db_session() as session:
            consent = (
                (
                    await session.execute(
                        select(PushConsent).where(
                            PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert consent.quota_remaining == 1  # 未下发不扣配额

    async def test_no_quota_skipped(self, client, db_session):
        """从未授权（配额 0）→ 判定产事件，下发记 skipped_no_quota。"""
        await _seed_low_stock(db_session)

        resp = await client.post("/api/v1/push/evaluate")
        data = resp.json()["data"]
        events = {e["key"]: e for e in data["events"]}
        assert events["low_stock:白菜"]["outcome"] == "skipped_no_quota"

        rows = await _notification_logs(db_session)
        assert [r.status for r in rows] == ["skipped_no_quota"]

    async def test_declined_skipped_no_quota(self, client, db_session):
        """明确拒绝（declined）后即使有余量也不推送。"""
        await _seed_low_stock(db_session)
        await _grant_quota(client, times=2)
        await client.post("/api/v1/push/consent", json={"accepted": False})

        resp = await client.post("/api/v1/push/evaluate")
        events = {e["key"]: e for e in resp.json()["data"]["events"]}
        assert events["low_stock:白菜"]["outcome"] == "skipped_no_quota"

    async def test_dedup_within_24h(self, client, db_session):
        """P1-2：同 event_key 24h 内去重 —— 第二次评估不再下发、不落新流水。"""
        await _seed_low_stock(db_session)
        await _grant_quota(client, times=2)

        first = (await client.post("/api/v1/push/evaluate")).json()["data"]
        assert first["events"][0]["outcome"] == "sent"

        second = (await client.post("/api/v1/push/evaluate")).json()["data"]
        events = {e["key"]: e for e in second["events"]}
        assert events["low_stock:白菜"]["outcome"] == "suppressed_duplicate"
        assert second["log"] == []  # 抑制不产生新流水

        rows = await _notification_logs(db_session)
        assert len(rows) == 1  # 24h 窗口内同事件只留一条 sent
        async with db_session() as session:
            consent = (
                (
                    await session.execute(
                        select(PushConsent).where(
                            PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert consent.quota_remaining == 1  # 只扣一次

    async def test_daily_cap_two(self, client, db_session):
        """P1-2：单商户每日 ≤2 条 —— 第 3、4 个事件当日被抑制。"""
        await _seed_low_stock(db_session, product_id=1)  # low_stock:白菜
        await _seed_low_stock(db_session, product_id=2)  # low_stock:土豆
        await _seed_rain_tomorrow(db_session, prob="60.0")  # rain_tomorrow
        await _seed_expiring_batch(db_session)  # expiring_batch
        await _grant_quota(client, times=5)

        data = (await client.post("/api/v1/push/evaluate")).json()["data"]
        outcomes = {e["key"]: e["outcome"] for e in data["events"]}
        assert len(outcomes) == 4  # 四类事件全部判定出来
        sent = [k for k, v in outcomes.items() if v == "sent"]
        capped = [k for k, v in outcomes.items() if v == "suppressed_daily_cap"]
        assert len(sent) == 2
        assert len(capped) == 2

        rows = await _notification_logs(db_session)
        assert sorted(r.status for r in rows) == ["sent", "sent"]
        async with db_session() as session:
            consent = (
                (
                    await session.execute(
                        select(PushConsent).where(
                            PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .one()
            )
            assert consent.quota_remaining == 3  # 5 - 2

    async def test_rain_and_expiring_messages_directional_only(self, client, db_session):
        """降雨/临期事件文案只含方向性提示（合规：不含金额/销量数字）。"""
        await _seed_rain_tomorrow(db_session, prob="60.0")
        await _seed_expiring_batch(db_session)
        await _grant_quota(client, times=2)

        data = (await client.post("/api/v1/push/evaluate")).json()["data"]
        messages = {e["key"]: e["message"] for e in data["events"]}
        assert "rain_tomorrow" in messages
        assert "expiring_batch" in messages
        for msg in messages.values():
            assert not any(ch.isdigit() for ch in msg)

    async def test_no_events_returns_empty(self, client):
        """无风险数据 → 空事件、空流水、code 0（不报错）。"""
        resp = await client.post("/api/v1/push/evaluate")
        assert resp.status_code == 200
        assert resp.json()["code"] == 0
        assert resp.json()["data"] == {"events": [], "log": []}

    async def test_zero_outbound_without_credentials(self, client, db_session, monkeypatch):
        """未配置微信凭证 → 零外呼：httpx.AsyncClient 一旦被构造即失败。"""
        # 显式钉住"未配置"（防本地 .env 泄漏进测试）
        monkeypatch.setattr(settings, "wechat_mini_appid", "")
        monkeypatch.setattr(settings, "wechat_mini_secret", "")
        monkeypatch.setattr(settings, "push_template_id", "")

        def _forbidden_client(*args, **kwargs):
            raise AssertionError("未配置微信凭证时不得发起任何 httpx 外呼")

        monkeypatch.setattr(httpx, "AsyncClient", _forbidden_client)

        await _seed_low_stock(db_session)
        await _grant_quota(client, times=1)

        resp = await client.post("/api/v1/push/evaluate")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["events"][0]["outcome"] == "sent"  # 模拟成功（未外呼）
        assert data["log"][0]["status"] == "sent"

    async def test_wechat_failure_recorded_as_failed(self, client, db_session, monkeypatch):
        """配齐凭证但微信侧报错 → 记 failed、不扣配额（不外抛）。"""
        from app.services import push_notice as _pn

        # 测试卫生：假 token 会进进程级缓存，用后必须清（见 _reset_access_token_cache）
        _pn._reset_access_token_cache()
        try:

            class _FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc_info):
                    return False

                async def get(self, *args, **kwargs):
                    import json

                    return httpx.Response(
                        200, text=json.dumps({"access_token": "fake-token", "expires_in": 7200})
                    )

                async def post(self, *args, **kwargs):
                    import json

                    return httpx.Response(
                        200,
                        text=json.dumps({"errcode": 40003, "errmsg": "invalid openid"}),
                    )

            monkeypatch.setattr(settings, "wechat_mini_appid", "wx-test")
            monkeypatch.setattr(settings, "wechat_mini_secret", "secret-test")
            monkeypatch.setattr(settings, "push_template_id", "tmpl-test")
            monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

            await _seed_low_stock(db_session)
            await _grant_quota(client, times=1)

            resp = await client.post("/api/v1/push/evaluate")
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert data["events"][0]["outcome"] == "failed"
            assert (
                "40003" in data["log"][0]["detail"] or "invalid openid" in data["log"][0]["detail"]
            )

            async with db_session() as session:
                consent = (
                    (
                        await session.execute(
                            select(PushConsent).where(
                                PushConsent.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
                            )
                        )
                    )
                    .scalars()
                    .one()
                )
                assert consent.quota_remaining == 1  # 下发失败不扣一次性订阅配额
        finally:
            _pn._reset_access_token_cache()
