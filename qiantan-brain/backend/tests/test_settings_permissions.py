"""商户级设置写权限：老板/店长可改，收银员等一线员工不可改。

覆盖 PUT /auth/me、/auth/me/preferences、/push/settings。
"""

import pytest


pytestmark = pytest.mark.asyncio

CASHIER = {"X-Test-Token-Role": "cashier"}
MANAGER = {"X-Test-Token-Role": "manager"}


class TestMerchantSettingsPermissions:
    async def test_cashier_cannot_update_preferences(self, client):
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_city": "北京"},
            headers=CASHIER,
        )
        assert res.status_code == 403

    async def test_manager_can_update_preferences(self, client):
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_city": "北京"},
            headers=MANAGER,
        )
        assert res.status_code == 200
        # 还原，避免偏好跨用例污染
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_city": "上海"},
            headers=MANAGER,
        )

    async def test_cashier_cannot_rename_stall(self, client):
        res = await client.put(
            "/api/v1/auth/me",
            json={"name": "被篡改的摊位"},
            headers=CASHIER,
        )
        assert res.status_code == 403

    async def test_cashier_cannot_toggle_push(self, client):
        res = await client.put(
            "/api/v1/push/settings",
            json={"enabled": False},
            headers=CASHIER,
        )
        assert res.status_code == 403

    async def test_manager_can_toggle_push(self, client):
        res = await client.put(
            "/api/v1/push/settings",
            json={"enabled": False},
            headers=MANAGER,
        )
        assert res.status_code == 200
        await client.put(
            "/api/v1/push/settings",
            json={"enabled": True},
            headers=MANAGER,
        )
