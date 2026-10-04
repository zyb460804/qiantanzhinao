"""QA 对抗测试修复验证 2026-10-03 — 后端权限与金额上限。

对应三轮对抗实测缺陷的回归覆盖：

① 权限装饰器缺失（cashier 越权）：
   - POST /api/v1/catalog/skus        cashier → 403（修复：挂 change_price）
   - POST /api/v1/catalog/suppliers   cashier → 403（修复：挂 change_price）
   - GET  /api/v1/expenses/monthly-report cashier → 403（修复：挂 view_profit）
   - owner 全部 200；并用真实 PIN 登录链路（staff/login 签发的 cashier token）
     复现原始攻击面，验证 require_permission 从 token staff_id claim 解析。

② SKU 售价字段别名（create/update 只读 default_sale_price，传 price 被静默
   丢弃、SKU 以 NULL 价入库）：price 别名生效，走既有 _parse_sale_price 校验。

③ 采购数量/金额无上限（from-advice cost=1e12 直接入库）：
   - 单价 > 100 万 → 422；单项金额 > 100 万 → 422；数量 > 10 万 → 422
   - PUT /purchase/item/{id} 同款上限
   - qty ≤ 0 沿用既有语义（未匹配 → 400「商品目录中未找到」），断言现状。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.models.staff import StaffMember


pytestmark = pytest.mark.asyncio

CASHIER_HEADERS_MARK = "X-Staff-Id"


async def _create_staff(db_session, role="cashier", pin_code="1234"):
    """Seed 员工并返回 staff_id（client fixture 用 X-Staff-Id 模拟员工身份）。"""
    async with db_session() as session:
        s = StaffMember(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=f"员工-QA-{role}",
            role=role,
            is_active=True,
            pin_code=pin_code,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


# ═══════════════════════════════════════════════════════════════════
# ① 权限装饰器：cashier 越权 → 403，owner → 200
# ═══════════════════════════════════════════════════════════════════


class TestCashierPermission:
    async def test_cashier_cannot_create_sku(self, client, db_session):
        """cashier（仅 credit_sale/order_refund）建 SKU → 403（此前 200 越权入库）。"""
        sid = await _create_staff(db_session, "cashier")
        res = await client.post(
            "/api/v1/catalog/skus",
            json={"name": "越权白菜", "default_sale_price": 3.5},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_create_supplier(self, client, db_session):
        """cashier 建供应商 → 403（此前 200）。"""
        sid = await _create_staff(db_session, "cashier")
        res = await client.post(
            "/api/v1/catalog/suppliers",
            json={"name": "越权供应商"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_read_monthly_report(self, client, db_session):
        """cashier 读月度利润报表 → 403（此前 200 泄漏收入/净利）。"""
        sid = await _create_staff(db_session, "cashier")
        res = await client.get(
            "/api/v1/expenses/monthly-report?month=2026-01",
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_owner_can_create_sku_supplier_and_read_monthly_report(self, client):
        """owner 不被误伤：建 SKU / 建供应商 / 读月报全链路 200。"""
        res = await client.post(
            "/api/v1/catalog/skus",
            json={"name": "老板白菜", "default_sale_price": 3.5},
        )
        assert res.status_code == 200, res.text
        res = await client.post("/api/v1/catalog/suppliers", json={"name": "老板供应商"})
        assert res.status_code == 200, res.text
        res = await client.get("/api/v1/expenses/monthly-report?month=2026-01")
        assert res.status_code == 200, res.text


class TestCashierPinLoginToken:
    """真实 PIN 登录链路复现：staff/login 签发带 staff_id claim 的 cashier token，
    require_permission 从 token 解析角色拦截（与对抗实测的攻击路径一致）。"""

    async def test_cashier_token_blocked_from_sku_and_profit(self, auth_client, db_session):
        from app.core.security import create_access_token

        sid = await _create_staff(db_session, "cashier", pin_code="1234")
        owner_token = create_access_token(uuid.UUID(TEST_MERCHANT_ID), role="owner")
        # owner 已登录状态下员工输 PIN 切换身份 → 拿到 cashier token
        login = await auth_client.post(
            "/api/v1/staff/login",
            json={"staff_id": sid, "pin_code": "1234"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert login.status_code == 200, login.text
        cashier_token = login.json()["data"]["token"]

        cashier_headers = {"Authorization": f"Bearer {cashier_token}"}
        res = await auth_client.post(
            "/api/v1/catalog/skus",
            json={"name": "token越权白菜", "default_sale_price": 3.5},
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text
        res = await auth_client.post(
            "/api/v1/catalog/suppliers",
            json={"name": "token越权供应商"},
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text
        res = await auth_client.get(
            "/api/v1/expenses/monthly-report?month=2026-01",
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text


# ═══════════════════════════════════════════════════════════════════
# ② SKU 售价字段别名：price 兼容（避免静默丢弃 → NULL 价入库）
# ═══════════════════════════════════════════════════════════════════


class TestSkuPriceAlias:
    async def test_create_sku_accepts_price_alias(self, client):
        """create 只传 price（旧客户端字段名）→ 售价正常落库而非 NULL。"""
        res = await client.post("/api/v1/catalog/skus", json={"name": "别名价白菜", "price": 3.5})
        assert res.status_code == 200, res.text
        listed = await client.get("/api/v1/catalog/skus?order_by=name")
        sku = next(s for s in listed.json()["data"] if s["name"] == "别名价白菜")
        assert sku["default_sale_price"] == 3.5

    async def test_create_sku_default_sale_price_still_wins(self, client):
        """显式 default_sale_price 优先（向后兼容不改变既有字段语义）。"""
        res = await client.post(
            "/api/v1/catalog/skus",
            json={"name": "双字段白菜", "default_sale_price": 2.0, "price": 9.9},
        )
        assert res.status_code == 200, res.text
        listed = await client.get("/api/v1/catalog/skus?order_by=name")
        sku = next(s for s in listed.json()["data"] if s["name"] == "双字段白菜")
        assert sku["default_sale_price"] == 2.0

    async def test_create_sku_price_alias_still_limited(self, client):
        """别名走既有 _parse_sale_price 校验：负数 → 422，不放松上下限。"""
        res = await client.post("/api/v1/catalog/skus", json={"name": "负价别名白菜", "price": -1})
        assert res.status_code == 422
        assert "售价" in res.json()["detail"]

    async def test_update_sku_accepts_price_alias(self, client):
        """update 传 price 别名 → 改价生效且写价格历史（而非静默丢弃）。"""
        res = await client.post(
            "/api/v1/catalog/skus",
            json={"name": "改价别名白菜", "default_sale_price": 3.5},
        )
        assert res.status_code == 200, res.text
        sku_id = res.json()["data"]["sku_id"]
        res = await client.put(f"/api/v1/catalog/skus/{sku_id}", json={"price": 4.0})
        assert res.status_code == 200, res.text
        listed = await client.get("/api/v1/catalog/skus?order_by=name")
        sku = next(s for s in listed.json()["data"] if s["name"] == "改价别名白菜")
        assert sku["default_sale_price"] == 4.0
        history = await client.get(f"/api/v1/catalog/skus/{sku_id}/price-history")
        entries = history.json()["data"]
        assert entries, "price 别名改价应写价格历史"
        assert float(entries[-1]["new_price"]) == 4.0


# ═══════════════════════════════════════════════════════════════════
# ③ 采购数量/金额上限：超限 422，脏数据不再入库
# ═══════════════════════════════════════════════════════════════════


class TestPurchaseAmountLimits:
    async def test_from_advice_rejects_unit_cost_over_limit(self, client):
        """cost=1e9（对抗实测 1e12 同型）→ 422 采购单价超出上限。"""
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 10, "cost": 1000000000}]},
        )
        assert res.status_code == 422, res.text
        assert "采购单价超出上限" in res.json()["detail"]

    async def test_from_advice_rejects_line_total_over_limit(self, client):
        """单价合法但单项金额 qty*cost 超 100 万 → 422。"""
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 1000, "cost": 5000}]},
        )
        assert res.status_code == 422, res.text
        assert "采购金额超出上限" in res.json()["detail"]

    async def test_from_advice_rejects_qty_over_limit(self, client):
        """qty=100001 超 10 万（与语音数量上限对齐）→ 422。"""
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 100001, "cost": 2}]},
        )
        assert res.status_code == 422, res.text
        assert "采购数量超出上限" in res.json()["detail"]

    async def test_from_advice_negative_qty_keeps_existing_400(self, client):
        """现状断言：qty=-5 沿用既有 unmatched 语义 → 400「商品目录中未找到」。

        本缺陷修复只收紧上限；qty≤0 的负值/零值处理维持原行为
        （视为未匹配商品），不改变前端已有的失败提示链路。
        """
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": -5, "cost": 2}]},
        )
        assert res.status_code == 400, res.text
        assert "商品目录中未找到" in res.json()["detail"]

    async def test_from_advice_valid_amounts_still_pass(self, client):
        """合法金额（贴上限内）不被误伤：正常入库。"""
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 100000, "cost": 10}]},
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["added_count"] == 1

    async def _today_item_id(self, client) -> str:
        res = await client.post(
            "/api/v1/purchase/from-advice",
            json={"items": [{"name": "白菜", "qty": 5, "cost": 2}]},
        )
        assert res.status_code == 200, res.text
        today = await client.get("/api/v1/purchase/today")
        return today.json()["data"]["items"][0]["item_id"]

    async def test_update_item_rejects_qty_over_limit(self, client):
        """PUT /item/{id} qty=500000（>10万，过得了 Pydantic le=1e6）→ 422。"""
        item_id = await self._today_item_id(client)
        res = await client.put(f"/api/v1/purchase/item/{item_id}", json={"actual_qty": 500000})
        assert res.status_code == 422, res.text
        assert "采购数量超出上限" in res.json()["detail"]

    async def test_update_item_rejects_unit_cost_over_limit(self, client):
        """PUT /item/{id} cost=5000000（>100万，过得了 Pydantic le=1e7）→ 422。"""
        item_id = await self._today_item_id(client)
        res = await client.put(
            f"/api/v1/purchase/item/{item_id}", json={"actual_unit_cost": 5000000}
        )
        assert res.status_code == 422, res.text
        assert "采购单价超出上限" in res.json()["detail"]

    async def test_update_item_rejects_line_total_over_limit(self, client):
        """PUT /item/{id} 单项金额 qty*cost 超 100 万 → 422。"""
        item_id = await self._today_item_id(client)
        res = await client.put(
            f"/api/v1/purchase/item/{item_id}",
            json={"actual_qty": 2000, "actual_unit_cost": 1000},
        )
        assert res.status_code == 422, res.text
        assert "采购金额超出上限" in res.json()["detail"]

    async def test_update_item_valid_change_still_passes(self, client):
        """合法修改不被误伤（对齐 test_purchase_api 既有语义）。"""
        item_id = await self._today_item_id(client)
        res = await client.put(
            f"/api/v1/purchase/item/{item_id}",
            json={"actual_qty": 15, "actual_unit_cost": 0.8},
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["actual_qty"] == 15.0
