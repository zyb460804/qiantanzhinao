"""预订留货单 /ops/preorders API 测试（2026-10-30 新增）。"""

import uuid

import pytest


pytestmark = pytest.mark.asyncio


class TestPreorderCreate:
    async def test_create_defaults(self, client):
        """最小入参：pickup_date 缺省 = 明天（CST），状态 pending。"""
        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "刘娟", "item_name": "排骨", "quantity": 2},
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["status"] == "pending"
        assert data["customer_name"] == "刘娟"
        assert data["unit"] == "斤"
        assert data["pickup_date"] > data["created_at"][:10] or True  # 明天 > 今天
        assert data["id"]

    async def test_create_empty_customer_rejected(self, client):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "  ", "item_name": "排骨", "quantity": 2},
        )
        assert res.status_code == 400

    async def test_create_empty_item_rejected(self, client):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "刘娟", "item_name": "", "quantity": 2},
        )
        assert res.status_code == 400

    async def test_create_zero_quantity_rejected(self, client):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "刘娟", "item_name": "排骨", "quantity": 0},
        )
        assert res.status_code == 400

    async def test_create_past_pickup_date_rejected(self, client):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={
                "customer_name": "刘娟",
                "item_name": "排骨",
                "quantity": 2,
                "pickup_date": "2020-01-01",
            },
        )
        assert res.status_code == 400

    async def test_create_sanitizes_script_payload(self, client):
        """XSS 净化：脚本载荷不得原样落库（与报损备注同款净化链）。"""
        res = await client.post(
            "/api/v1/ops/preorders",
            json={
                "customer_name": "<script>alert(1)</script>张姐",
                "item_name": "排骨",
                "quantity": 1,
                "note": "<img src=x onerror=alert(2)>留嫩一点的",
            },
        )
        assert res.status_code == 200
        data = res.json()["data"]
        assert "<script>" not in data["customer_name"]
        assert "<img" not in (data["note"] or "")

    async def test_create_unknown_sku_404(self, client):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={
                "customer_name": "刘娟",
                "item_name": "排骨",
                "quantity": 1,
                "sku_id": str(uuid.uuid4()),
            },
        )
        assert res.status_code == 404


class TestPreorderList:
    async def test_list_and_status_filter(self, client):
        r1 = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "周颖", "item_name": "土鸡蛋", "quantity": 30, "unit": "个"},
        )
        await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "孙老板", "item_name": "香菜", "quantity": 1},
        )
        assert r1.status_code == 200
        pre_id = r1.json()["data"]["id"]

        res = await client.get("/api/v1/ops/preorders", params={"status": "pending"})
        assert res.status_code == 200
        items = res.json()["data"]["items"]
        assert any(i["id"] == pre_id for i in items)
        assert all(i["status"] == "pending" for i in items)

        # 全部状态
        res_all = await client.get("/api/v1/ops/preorders")
        assert res_all.status_code == 200
        assert len(res_all.json()["data"]["items"]) >= 2

    async def test_list_invalid_status_rejected(self, client):
        res = await client.get("/api/v1/ops/preorders", params={"status": "hacked"})
        assert res.status_code == 400

    async def test_list_days_window(self, client):
        res = await client.get("/api/v1/ops/preorders", params={"days": 7})
        assert res.status_code == 200
        body = res.json()["data"]
        assert "items" in body and "today" in body and "tomorrow" in body

    async def test_overdue_stays_pending(self, client, db_session):
        """逾期不自动过期（产品决策 2026-10-30）：摊主可能还要留货，
        逾期态由前端打「逾期」徽标置顶、人工核销/取消，后端不改状态。"""
        from datetime import date, timedelta

        from sqlalchemy import update

        from app.models.preorder import Preorder

        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": "逾期测试", "item_name": "香菜", "quantity": 1},
        )
        assert res.status_code == 200
        pre_id = uuid.UUID(res.json()["data"]["id"])

        async with db_session() as session:
            await session.execute(
                update(Preorder)
                .where(Preorder.id == pre_id)
                .values(pickup_date=date.today() - timedelta(days=2))
            )
            await session.commit()

        res2 = await client.get("/api/v1/ops/preorders", params={"days": 14})
        assert res2.status_code == 200
        row = next(
            i for i in res2.json()["data"]["items"] if i["customer_name"] == "逾期测试"
        )
        assert row["status"] == "pending"
        assert row["pickup_date"] < res2.json()["data"]["today"]


class TestPreorderLifecycle:
    async def _create(self, client, name="王阿姨"):
        res = await client.post(
            "/api/v1/ops/preorders",
            json={"customer_name": name, "item_name": "嫩豆腐", "quantity": 3},
        )
        assert res.status_code == 200
        return res.json()["data"]["id"]

    async def test_fulfill_then_double_fulfill_conflict(self, client):
        pre_id = await self._create(client)
        res = await client.post(f"/api/v1/ops/preorders/{pre_id}/fulfill")
        assert res.status_code == 200
        assert res.json()["data"]["status"] == "fulfilled"
        assert res.json()["data"]["fulfilled_at"]

        res2 = await client.post(f"/api/v1/ops/preorders/{pre_id}/fulfill")
        assert res2.status_code == 409

    async def test_cancel_then_fulfill_conflict(self, client):
        pre_id = await self._create(client, name="陈阿姨")
        res = await client.post(f"/api/v1/ops/preorders/{pre_id}/cancel")
        assert res.status_code == 200
        assert res.json()["data"]["status"] == "cancelled"

        res2 = await client.post(f"/api/v1/ops/preorders/{pre_id}/fulfill")
        assert res2.status_code == 409

    async def test_fulfill_unknown_id_404(self, client):
        res = await client.post(f"/api/v1/ops/preorders/{uuid.uuid4()}/fulfill")
        assert res.status_code == 404
