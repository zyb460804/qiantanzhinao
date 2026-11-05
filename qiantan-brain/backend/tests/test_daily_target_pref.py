"""每日营收目标偏好（/auth/me/preferences）测试 — 2026-10-31 新增。

目标存 Merchant.preferences JSON，无需迁移；本组用例使用独立商户避免跨用例污染。
"""

import uuid

import pytest


pytestmark = pytest.mark.asyncio


def _headers():
    return {"X-Test-Merchant-Id": str(uuid.uuid4())}


class TestDailyRevenueTarget:
    async def test_default_is_zero(self, client):
        res = await client.get("/api/v1/auth/me/preferences", headers=_headers())
        assert res.status_code == 200
        assert res.json()["data"]["daily_revenue_target"] == 0

    async def test_set_and_read_back(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": 800},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["daily_revenue_target"] == 800

    async def test_zero_clears_target(self, client):
        headers = _headers()
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": 800},
            headers=headers,
        )
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": 0},
            headers=headers,
        )
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["daily_revenue_target"] == 0

    @pytest.mark.parametrize("bad", ["abc", -1, 10000001])
    async def test_invalid_values_rejected(self, client, bad):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": bad},
            headers=headers,
        )
        assert res.status_code == 422
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["daily_revenue_target"] == 0

    async def test_push_alias_mirrors(self, client):
        """摊位设置旧键 notification_enabled 必须同步到推送真实开关 push_enabled。"""
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"notification_enabled": False},
            headers=headers,
        )
        assert res.status_code == 200
        data = (await client.get(
            "/api/v1/auth/me/preferences", headers=headers
        )).json()["data"]
        assert data["push_enabled"] is False
        assert data["notification_enabled"] is False

    async def test_push_settings_mirrors_alias_back(self, client):
        """「我的」页推送开关写 push_enabled，摊位设置读取时应一致。"""
        headers = _headers()
        res = await client.put(
            "/api/v1/push/settings", json={"enabled": False}, headers=headers
        )
        assert res.status_code == 200
        data = (await client.get(
            "/api/v1/auth/me/preferences", headers=headers
        )).json()["data"]
        assert data["push_enabled"] is False
        assert data["notification_enabled"] is False

    async def test_other_preference_keys_unaffected(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": 600, "voice_dialect": "mandarin"},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        data = got.json()["data"]
        assert data["daily_revenue_target"] == 600
        assert data["voice_dialect"] == "mandarin"
