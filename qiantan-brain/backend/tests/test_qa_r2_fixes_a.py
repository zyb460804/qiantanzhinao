"""QA 第二轮对抗测试修复验证 2026-10-03（A 组：catalog / expense / shares）。

对应第二轮对抗实测缺陷的回归覆盖：

① N1（P1）supplier 全部写端点无权限：
   cashier（仅 credit_sale/order_refund）此前可越权
   PUT / DELETE /api/v1/catalog/suppliers/{id}（实测改名/删除均 200），
   以及 POST /suppliers/{id}/products、DELETE /supplier-products/{id}、
   POST /suppliers/{id}/recalculate-score。
   修复：与 create_supplier/create_sku 同款挂 require_permission("change_price")
   → cashier 403，owner 200。

② N2（P1）导出月报泄露利润：
   cashier 此前可 GET /api/v1/expenses/export/monthly 导出利润数据（200）。
   修复：与同文件 monthly-report 同款挂 require_permission("view_profit")
   → cashier 403，owner 200。

③ N7（P2）分账比例可超 100%：
   POST /api/v1/shares basis="percent" amount=150 此前 200 落库。
   修复：路由层校验 percent>100 → 422「分账比例不能超过 100%」；
   percent=100（全分）合法，0 由 Pydantic gt=0 拦，fixed 维持 1e6 上限不变。

cashier/owner 身份构造参照上轮 tests/test_qa_cashier_perm_20261003.py：
   - client fixture + X-Staff-Id 头（require_permission 的兼容解析路径）；
   - auth_client + staff/login 真实 PIN 登录签发 cashier token（与对抗
     实测攻击路径一致，require_permission 从 token staff_id claim 解析）。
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


async def _create_staff(db_session, role="cashier", pin_code="1234"):
    """Seed 员工并返回 staff_id（client fixture 用 X-Staff-Id 模拟员工身份）。"""
    async with db_session() as session:
        s = StaffMember(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=f"员工-QA-R2-{role}",
            role=role,
            is_active=True,
            pin_code=pin_code,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


async def _create_supplier(client, name="R2供应商") -> str:
    """owner（默认 client 身份）建供应商，返回 supplier_id。"""
    res = await client.post("/api/v1/catalog/suppliers", json={"name": name})
    assert res.status_code == 200, res.text
    return res.json()["data"]["supplier_id"]


async def _create_sku(client, name="R2白菜") -> str:
    """owner 建 SKU，返回 sku_id。"""
    res = await client.post("/api/v1/catalog/skus", json={"name": name, "default_sale_price": 3.5})
    assert res.status_code == 200, res.text
    return res.json()["data"]["sku_id"]


async def _add_supplier_product(client, supplier_id: str, sku_id: str) -> str:
    """owner 建立供应关联，返回关联 id。"""
    res = await client.post(
        f"/api/v1/catalog/suppliers/{supplier_id}/products",
        json={"sku_id": sku_id, "last_price": 2.5},
    )
    assert res.status_code == 200, res.text
    return res.json()["data"]["id"]


# ═══════════════════════════════════════════════════════════════════
# ① N1：supplier 写端点 — cashier 403，owner 200
# ═══════════════════════════════════════════════════════════════════


class TestSupplierWritePermissions:
    async def test_cashier_cannot_update_supplier(self, client, db_session):
        """cashier PUT supplier 改名 → 403（修复前 200 越权改名成功）。"""
        sid = await _create_staff(db_session, "cashier")
        supplier_id = await _create_supplier(client, name="改名目标供应商")
        res = await client.put(
            f"/api/v1/catalog/suppliers/{supplier_id}",
            json={"name": "越权改名供应商"},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_delete_supplier(self, client, db_session):
        """cashier DELETE supplier → 403（修复前 200 越权删除成功）。"""
        sid = await _create_staff(db_session, "cashier")
        supplier_id = await _create_supplier(client, name="删除目标供应商")
        res = await client.delete(
            f"/api/v1/catalog/suppliers/{supplier_id}",
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_add_supplier_product(self, client, db_session):
        """cashier POST suppliers/{id}/products（含报价）→ 403。"""
        sid = await _create_staff(db_session, "cashier")
        supplier_id = await _create_supplier(client, name="关联目标供应商")
        sku_id = await _create_sku(client, name="关联目标白菜")
        res = await client.post(
            f"/api/v1/catalog/suppliers/{supplier_id}/products",
            json={"sku_id": sku_id, "last_price": 1.0},
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_remove_supplier_product(self, client, db_session):
        """cashier DELETE /supplier-products/{id} → 403。"""
        sid = await _create_staff(db_session, "cashier")
        supplier_id = await _create_supplier(client, name="解除关联目标供应商")
        sku_id = await _create_sku(client, name="解除关联目标白菜")
        sp_id = await _add_supplier_product(client, supplier_id, sku_id)
        res = await client.delete(
            f"/api/v1/catalog/supplier-products/{sp_id}",
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_recalculate_supplier_score(self, client, db_session):
        """cashier POST suppliers/{id}/recalculate-score（改写评分字段）→ 403。"""
        sid = await _create_staff(db_session, "cashier")
        supplier_id = await _create_supplier(client, name="评分目标供应商")
        res = await client.post(
            f"/api/v1/catalog/suppliers/{supplier_id}/recalculate-score",
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_cashier_cannot_export_monthly(self, client, db_session):
        """cashier GET /expenses/export/monthly → 403（修复前 200 导出利润）。"""
        sid = await _create_staff(db_session, "cashier")
        res = await client.get(
            "/api/v1/expenses/export/monthly?month=2026-10",
            headers={"X-Staff-Id": sid},
        )
        assert res.status_code == 403, res.text

    async def test_owner_supplier_write_chain_and_export_ok(self, client):
        """owner 不被误伤：supplier 全套写链路 + 导出月报全 200。"""
        supplier_id = await _create_supplier(client, name="老板供应商R2")
        sku_id = await _create_sku(client, name="老板白菜R2")

        res = await client.put(
            f"/api/v1/catalog/suppliers/{supplier_id}", json={"name": "老板供应商R2改名"}
        )
        assert res.status_code == 200, res.text

        res = await client.post(
            f"/api/v1/catalog/suppliers/{supplier_id}/products",
            json={"sku_id": sku_id, "last_price": 2.5},
        )
        assert res.status_code == 200, res.text
        sp_id = res.json()["data"]["id"]

        res = await client.post(f"/api/v1/catalog/suppliers/{supplier_id}/recalculate-score")
        assert res.status_code == 200, res.text

        res = await client.delete(f"/api/v1/catalog/supplier-products/{sp_id}")
        assert res.status_code == 200, res.text

        res = await client.delete(f"/api/v1/catalog/suppliers/{supplier_id}")
        assert res.status_code == 200, res.text

        res = await client.get("/api/v1/expenses/export/monthly?month=2026-10")
        assert res.status_code == 200, res.text


class TestCashierTokenRealLogin:
    """真实 PIN 登录链路复现（与对抗实测攻击路径一致）：staff/login 签发
    带 staff_id claim 的 cashier token，require_permission 从 token 解析拦截。"""

    async def test_cashier_token_blocked_from_supplier_write_and_export(
        self, auth_client, db_session
    ):
        from app.core.security import create_access_token

        sid = await _create_staff(db_session, "cashier", pin_code="1234")
        owner_token = create_access_token(uuid.UUID(TEST_MERCHANT_ID), role="owner")
        login = await auth_client.post(
            "/api/v1/staff/login",
            json={"staff_id": sid, "pin_code": "1234"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert login.status_code == 200, login.text
        cashier_token = login.json()["data"]["token"]

        # owner 经真实鉴权链路建供应商
        create = await auth_client.post(
            "/api/v1/catalog/suppliers",
            json={"name": "token链路供应商"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert create.status_code == 200, create.text
        supplier_id = create.json()["data"]["supplier_id"]

        cashier_headers = {"Authorization": f"Bearer {cashier_token}"}
        res = await auth_client.put(
            f"/api/v1/catalog/suppliers/{supplier_id}",
            json={"name": "token越权改名"},
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text
        res = await auth_client.delete(
            f"/api/v1/catalog/suppliers/{supplier_id}",
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text
        res = await auth_client.get(
            "/api/v1/expenses/export/monthly?month=2026-10",
            headers=cashier_headers,
        )
        assert res.status_code == 403, res.text


# ═══════════════════════════════════════════════════════════════════
# ③ N7：分账比例 percent>100 → 422；边界不误伤
# ═══════════════════════════════════════════════════════════════════


class TestHelperSharePercentCap:
    async def test_percent_150_rejected(self, client):
        """percent=150（对抗实测越界值）→ 422，不再落库。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "张帮工", "basis": "percent", "amount": 150},
        )
        assert res.status_code == 422, res.text
        assert "分账比例不能超过 100%" in res.json()["detail"]

    async def test_percent_just_over_100_rejected(self, client):
        """percent=100.01 边界 → 422（上限为闭区间 100）。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "张帮工", "basis": "percent", "amount": 100.01},
        )
        assert res.status_code == 422, res.text

    async def test_percent_100_full_share_accepted(self, client):
        """percent=100（全分）合法 → 200 落库。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "张帮工", "basis": "percent", "amount": 100},
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["basis"] == "percent"
        assert data["amount"] == 100.0

    async def test_fixed_100_still_accepted(self, client):
        """fixed=100 回归：fixed 语义不受 percent 上限影响 → 200。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "张帮工", "basis": "fixed", "amount": 100},
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["basis"] == "fixed"

    async def test_percent_zero_still_rejected_by_pydantic(self, client):
        """percent=0 现状断言：仍由既有 Pydantic gt=0 拦截 → 422。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "张帮工", "basis": "percent", "amount": 0},
        )
        assert res.status_code == 422, res.text
