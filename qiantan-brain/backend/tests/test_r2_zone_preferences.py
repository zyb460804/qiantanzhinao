"""R2 G4 · 摊位分区偏好（/auth/me/preferences）测试。

分区配置与 SKU 归属存 Merchant.preferences JSON，零新增表 / 零迁移。
覆盖：旧 preferences 兼容、zones 非法值 422、zone_assignments 悬空引用 422、
租户隔离、合法读写往返、写操作角色门禁不放宽。
"""

import uuid

import pytest


pytestmark = pytest.mark.asyncio

CASHIER = {"X-Test-Token-Role": "cashier"}

ZONES = [
    {"id": "veg", "name": "蔬菜区"},
    {"id": "meat", "name": "肉类区"},
]


def _headers():
    return {"X-Test-Merchant-Id": str(uuid.uuid4())}


class TestLegacyPreferencesCompat:
    async def test_default_zones_empty(self, client):
        res = await client.get("/api/v1/auth/me/preferences", headers=_headers())
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["zones"] == []
        assert data["zone_assignments"] == {}

    async def test_legacy_put_keeps_other_keys(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_city": "北京", "daily_revenue_target": 800},
            headers=headers,
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["merchant_city"] == "北京"
        assert data["daily_revenue_target"] == 800
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        d = got.json()["data"]
        assert d["zones"] == []
        assert d["zone_assignments"] == {}
        assert d["merchant_city"] == "北京"

    async def test_empty_body_ok(self, client):
        res = await client.put(
            "/api/v1/auth/me/preferences", json={}, headers=_headers()
        )
        assert res.status_code == 200


class TestZoneValidation:
    @pytest.mark.parametrize(
        "bad_zones",
        [
            "not-a-list",
            [{"id": "a", "name": "A区"}, {"id": "a", "name": "B区"}],
            [{"id": "a", "name": "   "}],
            [{"id": "a", "name": "X" * 21}],
            [{"id": "", "name": "A区"}],
            [{"id": "bad id!", "name": "A区"}],
            ["not-an-object"],
        ],
    )
    async def test_invalid_zones_422(self, client, bad_zones):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": bad_zones},
            headers=headers,
        )
        assert res.status_code == 422
        # 非法写入不落库
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["zones"] == []

    async def test_dangling_assignment_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": {"1": "ghost-zone"}},
            headers=headers,
        )
        assert res.status_code == 422
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["zone_assignments"] == {}

    async def test_assignment_without_zone_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zone_assignments": {"1": "veg"}},
            headers=headers,
        )
        assert res.status_code == 422

    async def test_assignments_not_dict_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": ["veg"]},
            headers=headers,
        )
        assert res.status_code == 422


class TestZoneRoundtrip:
    async def test_valid_write_read_back(self, client):
        headers = _headers()
        assignments = {"1": "veg", "2": "meat", "3": "veg"}
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": assignments},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        d = got.json()["data"]
        assert d["zones"] == ZONES
        assert d["zone_assignments"] == assignments

    async def test_zone_name_sanitized_and_trimmed(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": [{"id": "veg", "name": "  蔬菜区  "}]},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["zones"][0]["name"] == "蔬菜区"

    async def test_delete_zone_prunes_dangling_assignments(self, client):
        headers = _headers()
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": {"1": "veg", "2": "meat"}},
            headers=headers,
        )
        # 只删掉 meat 分区，不重传 assignments：悬空项应被自动剔除，不 422。
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": [{"id": "veg", "name": "蔬菜区"}]},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["zone_assignments"] == {"1": "veg"}

    async def test_zone_write_does_not_clobber_other_prefs(self, client):
        headers = _headers()
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_city": "杭州", "risk_profile": "aggressive"},
            headers=headers,
        )
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES},
            headers=headers,
        )
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        d = got.json()["data"]
        assert d["merchant_city"] == "杭州"
        assert d["risk_profile"] == "aggressive"
        assert d["zones"] == ZONES


class TestTenantIsolationAndGate:
    async def test_zones_isolated_between_merchants(self, client):
        a = _headers()
        b = _headers()
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": {"1": "veg"}},
            headers=a,
        )
        got = await client.get("/api/v1/auth/me/preferences", headers=b)
        d = got.json()["data"]
        assert d["zones"] == []
        assert d["zone_assignments"] == {}

    async def test_cashier_cannot_write_zones(self, client):
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES},
            headers=CASHIER,
        )
        assert res.status_code == 403
