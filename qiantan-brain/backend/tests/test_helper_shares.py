"""帮工日结分账（记录型）API 测试。

覆盖：
  - CRUD（创建默认今天 / 关联员工 / 指定日期、按日与区间查询合计、删除）
  - 权限（owner/manager 可写、cashier 读写删均 403，角色注入走
    X-Test-Token-Role，与 test_staff_permissions 的员工身份注入同链路）
  - 日结锁（该日 closed 后 POST/DELETE 均 409，其他日期不受影响；
    种法参考 test_settlement_guard 的直接落行方式）
  - 金额边界（0 / 负数 / 超 1000000 / 非数字 → 422；恰为 1000000 可入账）
  - 跨商户隔离（404 / 列表不串）
  - 日结详情集成（GET /pos/daily-settlement/{date} 追加
    helper_shares_total / helper_shares_count，open 与 closed 两条路径）
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today
from app.models.helper_share import HelperShare
from app.models.pos import DailySettlement
from app.models.staff import StaffMember


OTHER_MERCHANT_ID = "00000000-0000-0000-0000-0000000000ee"


async def _seed_staff(db_session, role="cashier", name="帮工甲"):
    async with db_session() as session:
        s = StaffMember(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            name=name,
            role=role,
            is_active=True,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


async def _seed_closed_settlement(db_session, day):
    """直接落一行 closed 日结（参考 test_settlement_guard 的种法）。"""
    async with db_session() as session:
        session.add(
            DailySettlement(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                date=day,
                status="closed",
            )
        )
        await session.commit()


async def _create_share(client, **overrides) -> dict:
    body = {
        "staff_name": "王帮工",
        "basis": "fixed",
        "amount": 80,
        **overrides,
    }
    res = await client.post("/api/v1/shares", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["code"] == 0
    return res.json()["data"]


# ═══════════════════════════════════════════════════════════════════
# CRUD
# ═══════════════════════════════════════════════════════════════════


class TestHelperShareCRUD:
    async def test_create_defaults_to_today(self, client):
        """缺省 share_date → CST 今天；信封 code=0；字段完整回显。"""
        data = await _create_share(client)
        assert data["share_date"] == cst_today().isoformat()
        assert data["basis"] == "fixed"
        assert data["amount"] == 80.0
        assert data["staff_name"] == "王帮工"
        assert data["staff_id"] is None
        assert data["note"] is None
        assert data["id"]

    async def test_create_with_staff_link_and_note(self, client, db_session):
        """带 staff_id（本商户在职员工）与备注创建。"""
        sid = await _seed_staff(db_session)
        day = (cst_today() - timedelta(days=1)).isoformat()
        data = await _create_share(
            client,
            staff_id=sid,
            share_date=day,
            basis="percent",
            amount=10,
            note="按流水10%",
        )
        assert data["staff_id"] == sid
        assert data["share_date"] == day
        assert data["basis"] == "percent"
        assert data["note"] == "按流水10%"

    async def test_create_with_foreign_staff_id_404(self, client):
        """staff_id 指向不存在的员工 → 404（不静默落 NULL）。"""
        res = await client.post(
            "/api/v1/shares",
            json={
                "staff_name": "王帮工",
                "staff_id": "99999999-9999-9999-9999-999999999999",
                "basis": "fixed",
                "amount": 50,
            },
        )
        assert res.status_code == 404

    async def test_list_by_date(self, client):
        await _create_share(client, amount=80)
        await _create_share(client, staff_name="李帮工", amount=20.5)
        res = await client.get(f"/api/v1/shares?date={cst_today().isoformat()}")
        assert res.status_code == 200
        payload = res.json()["data"]
        assert payload["count"] == 2
        assert payload["total"] == pytest.approx(100.5)
        names = {i["staff_name"] for i in payload["items"]}
        assert names == {"王帮工", "李帮工"}

    async def test_list_range_across_dates(self, client):
        """跨日期区间查询：合计与条数只含区间内记录。"""
        d1 = cst_today() - timedelta(days=2)
        d2 = cst_today() - timedelta(days=1)
        await _create_share(client, share_date=d1.isoformat(), amount=100)
        await _create_share(client, share_date=d2.isoformat(), amount=33.3)
        await _create_share(client, amount=7)  # 今天

        res = await client.get(f"/api/v1/shares?from={d2.isoformat()}&to={cst_today().isoformat()}")
        payload = res.json()["data"]
        assert payload["count"] == 2
        assert payload["total"] == pytest.approx(40.3)
        assert {i["share_date"] for i in payload["items"]} == {
            d2.isoformat(),
            cst_today().isoformat(),
        }

        res_all = await client.get(
            f"/api/v1/shares?from={d1.isoformat()}&to={cst_today().isoformat()}"
        )
        payload_all = res_all.json()["data"]
        assert payload_all["count"] == 3
        assert payload_all["total"] == pytest.approx(140.3)

    async def test_list_empty_day_returns_zero(self, client):
        res = await client.get("/api/v1/shares?date=2020-01-01")
        assert res.status_code == 200
        payload = res.json()["data"]
        # F1 口径修正后响应追加 basis 分桶字段（fixed_total/percent_items/
        # percent_amount），此断言按新响应形状更新（原断言锁定整包 dict 相等）。
        assert payload["items"] == []
        assert payload["total"] == 0.0
        assert payload["count"] == 0
        assert payload["fixed_total"] == 0.0
        assert payload["percent_items"] == []
        assert payload["percent_amount"] == 0.0

    async def test_list_invalid_range_400(self, client):
        res = await client.get("/api/v1/shares?from=2026-01-10&to=2026-01-01")
        assert res.status_code == 400

    async def test_delete_then_404(self, client):
        data = await _create_share(client)
        res = await client.delete(f"/api/v1/shares/{data['id']}")
        assert res.status_code == 200
        assert res.json()["code"] == 0
        again = await client.delete(f"/api/v1/shares/{data['id']}")
        assert again.status_code == 404


# ═══════════════════════════════════════════════════════════════════
# F1 口径修正：percent 分账按「当日日结 total_sales × 比例」物化，
# fixed（元）与 percent（百分数）不得混加。
# ═══════════════════════════════════════════════════════════════════


class TestHelperSharePercentBasis:
    async def _seed_today_sales(self, db_session, total: float):
        """种当日台账销售流水（当日无 closed 日结 → live total_sales 口径）。

        live total_sales = SaleOrder gross - 退款；这里直接种一笔已支付订单。
        """

        from decimal import Decimal as D

        from app.models.pos import Payment, SaleOrder

        async with db_session() as session:
            order = SaleOrder(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                order_no=f"share-pct-{total}",
                status="paid",
                total_amount=D(str(total)),
                paid_amount=D(str(total)),
            )
            session.add(order)
            await session.flush()
            session.add(
                Payment(
                    merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                    order_id=order.id,
                    method="cash",
                    amount=D(str(total)),
                    status="success",
                )
            )
            await session.commit()

    async def test_percent_not_mixed_with_fixed_in_list_total(self, client, db_session):
        """percent（10，表示 10%）+ fixed（80 元）：total = 80 + 10%×流水。

        当日流水 200 元（live，未日结）→ percent_amount = 20，total = 100；
        原混加口径会错误地给出 90（80 + 10 百分数）。
        """
        await self._seed_today_sales(db_session, 200)
        await _create_share(client, amount=80)  # fixed 80 元
        await _create_share(client, staff_name="李帮工", basis="percent", amount=10)

        res = await client.get(f"/api/v1/shares?date={cst_today().isoformat()}")
        assert res.status_code == 200
        payload = res.json()["data"]
        assert payload["count"] == 2
        assert payload["fixed_total"] == pytest.approx(80.0)
        assert payload["percent_amount"] == pytest.approx(20.0)
        assert payload["total"] == pytest.approx(100.0)
        assert len(payload["percent_items"]) == 1
        item = payload["percent_items"][0]
        assert item["staff_name"] == "李帮工"
        assert item["percent"] == pytest.approx(10.0)
        assert item["base_sales"] == pytest.approx(200.0)
        assert item["amount"] == pytest.approx(20.0)

    async def test_percent_uses_closed_snapshot_after_settlement(self, client, db_session):
        """closed：percent 物化基数取关闭快照 total_sales（不随快照后新流水漂移）。"""
        await self._seed_today_sales(db_session, 300)
        await _create_share(client, staff_name="王帮工", basis="percent", amount=10)
        res_close = await client.post(
            f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close"
        )
        assert res_close.status_code == 200
        # 关闭后再种流水（直接落库，绕过日结锁）：快照口径不应漂移。
        await self._seed_today_sales(db_session, 500)

        res = await client.get(f"/api/v1/shares?date={cst_today().isoformat()}")
        payload = res.json()["data"]
        assert payload["percent_amount"] == pytest.approx(30.0)  # 300 × 10%
        assert payload["total"] == pytest.approx(30.0)
        assert payload["percent_items"][0]["base_sales"] == pytest.approx(300.0)

    async def test_settlement_detail_percent_materialized(self, client, db_session):
        """日结详情 GET：percent 分账物化进 helper_shares_total（open 路径 live 基数）。"""
        await self._seed_today_sales(db_session, 150)
        await _create_share(client, amount=20)  # fixed 20 元
        await _create_share(client, staff_name="李帮工", basis="percent", amount=10)

        res = await client.get(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["status"] == "open"
        assert data["helper_shares_count"] == 2
        assert data["fixed_total"] == pytest.approx(20.0)
        assert data["percent_amount"] == pytest.approx(15.0)  # 150 × 10%
        assert data["helper_shares_total"] == pytest.approx(35.0)
        # 红线：分账不参与日结金额口径，total_sales 仍是流水本身。
        assert data["total_sales"] == pytest.approx(150.0)

    async def test_percent_multi_day_range_buckets_by_date(self, client, db_session):
        """区间查询：percent 逐日物化（各日基数独立），不跨日混算。"""
        yesterday = cst_today() - timedelta(days=1)
        # 昨天种流水 + 昨天 percent 5%：基数 100 → 5
        from decimal import Decimal as D

        from app.core.timezone import cst_day_bounds_utc
        from app.models.pos import Payment, SaleOrder

        day_start, _ = cst_day_bounds_utc(yesterday)
        async with db_session() as session:
            order = SaleOrder(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                order_no="share-pct-yda",
                status="paid",
                total_amount=D("100"),
                paid_amount=D("100"),
                created_at=day_start,
            )
            session.add(order)
            await session.flush()
            session.add(
                Payment(
                    merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                    order_id=order.id,
                    method="cash",
                    amount=D("100"),
                    status="success",
                    created_at=day_start,
                )
            )
            await session.commit()
        await self._seed_today_sales(db_session, 200)
        await _create_share(client, share_date=yesterday.isoformat(), basis="percent", amount=5)
        await _create_share(client, staff_name="李帮工", basis="percent", amount=10)

        res = await client.get(
            f"/api/v1/shares?from={yesterday.isoformat()}&to={cst_today().isoformat()}"
        )
        payload = res.json()["data"]
        assert payload["count"] == 2
        assert payload["fixed_total"] == 0.0
        assert payload["percent_amount"] == pytest.approx(25.0)  # 5 + 20
        assert payload["total"] == pytest.approx(25.0)
        by_day = {i["share_date"]: i for i in payload["percent_items"]}
        assert by_day[yesterday.isoformat()]["base_sales"] == pytest.approx(100.0)
        assert by_day[cst_today().isoformat()]["base_sales"] == pytest.approx(200.0)


# ═══════════════════════════════════════════════════════════════════
# 权限（ROLE_PERMISSIONS：view_profit = owner + manager；cashier 无）
# ═══════════════════════════════════════════════════════════════════


class TestHelperSharePermissions:
    async def test_owner_can_write(self, client):
        """默认 client 无角色头 → owner，可写。"""
        data = await _create_share(client)
        assert data["staff_name"] == "王帮工"

    async def test_manager_can_write_and_read(self, client):
        """manager 持有 view_profit → 可写可读。"""
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": 60},
            headers={"X-Test-Token-Role": "manager"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["staff_name"] == "王帮工"
        listing = await client.get("/api/v1/shares", headers={"X-Test-Token-Role": "manager"})
        assert listing.status_code == 200
        assert listing.json()["data"]["count"] == 1

    async def test_cashier_post_403(self, client):
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": 50},
            headers={"X-Test-Token-Role": "cashier"},
        )
        assert res.status_code == 403

    async def test_cashier_get_403(self, client):
        res = await client.get("/api/v1/shares", headers={"X-Test-Token-Role": "cashier"})
        assert res.status_code == 403

    async def test_cashier_delete_403(self, client):
        res = await client.delete(
            f"/api/v1/shares/{uuid.uuid4()}", headers={"X-Test-Token-Role": "cashier"}
        )
        assert res.status_code == 403


# ═══════════════════════════════════════════════════════════════════
# 日结锁（与全库 ensure_settlement_open 同口径）
# ═══════════════════════════════════════════════════════════════════


class TestHelperShareSettlementGuard:
    async def test_post_blocked_after_close(self, client, db_session):
        """今天已日结 → POST（默认今天）409。"""
        await _seed_closed_settlement(db_session, cst_today())
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": 80},
        )
        assert res.status_code == 409
        assert "日结已关闭" in res.json()["detail"]

    async def test_post_other_date_unaffected(self, client, db_session):
        """今天已日结不影响补记其他日期（昨天）。"""
        await _seed_closed_settlement(db_session, cst_today())
        yesterday = (cst_today() - timedelta(days=1)).isoformat()
        res = await client.post(
            "/api/v1/shares",
            json={
                "staff_name": "王帮工",
                "basis": "fixed",
                "amount": 80,
                "share_date": yesterday,
            },
        )
        assert res.status_code == 200

    async def test_delete_blocked_after_close(self, client, db_session):
        """该分账所属业务日已日结 → 删除 409（先落记录，再关日结）。"""
        data = await _create_share(client)
        await _seed_closed_settlement(db_session, cst_today())
        res = await client.delete(f"/api/v1/shares/{data['id']}")
        assert res.status_code == 409
        assert "日结已关闭" in res.json()["detail"]


# ═══════════════════════════════════════════════════════════════════
# 金额与入参边界（Pydantic Field(gt=0, le=1000000) → 422）
# ═══════════════════════════════════════════════════════════════════


class TestHelperShareAmountBounds:
    @pytest.mark.parametrize("amount", [0, -5, 1000000.01])
    async def test_out_of_bounds_422(self, client, amount):
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": amount},
        )
        assert res.status_code == 422

    async def test_upper_bound_accepted(self, client):
        data = await _create_share(client, amount=1000000)
        assert data["amount"] == 1000000.0

    async def test_non_numeric_amount_422(self, client):
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": "abc"},
        )
        assert res.status_code == 422

    async def test_invalid_basis_422(self, client):
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "ratio", "amount": 10},
        )
        assert res.status_code == 422

    async def test_empty_staff_name_422(self, client):
        res = await client.post(
            "/api/v1/shares",
            json={"staff_name": "", "basis": "fixed", "amount": 10},
        )
        assert res.status_code == 422

    async def test_future_date_422(self, client):
        tomorrow = (cst_today() + timedelta(days=1)).isoformat()
        res = await client.post(
            "/api/v1/shares",
            json={
                "staff_name": "王帮工",
                "basis": "fixed",
                "amount": 10,
                "share_date": tomorrow,
            },
        )
        assert res.status_code == 422


# ═══════════════════════════════════════════════════════════════════
# 跨商户隔离
# ═══════════════════════════════════════════════════════════════════


class TestHelperShareCrossMerchant:
    async def test_delete_other_merchant_404(self, client):
        """B 商户删 A 商户的分账 → 404（不暴露存在性）。"""
        data = await _create_share(client)
        res = await client.delete(
            f"/api/v1/shares/{data['id']}",
            headers={"X-Test-Merchant-Id": OTHER_MERCHANT_ID},
        )
        assert res.status_code == 404

    async def test_list_scoped_per_merchant(self, client):
        await _create_share(client, amount=88)
        res = await client.get(
            f"/api/v1/shares?date={cst_today().isoformat()}",
            headers={"X-Test-Merchant-Id": OTHER_MERCHANT_ID},
        )
        assert res.status_code == 200
        payload = res.json()["data"]
        assert payload["count"] == 0
        assert payload["total"] == 0.0


# ═══════════════════════════════════════════════════════════════════
# 日结详情集成（GET /pos/daily-settlement/{date} 附加只读字段）
# ═══════════════════════════════════════════════════════════════════


class TestSettlementDetailIntegration:
    async def test_open_detail_includes_helper_shares(self, client):
        """open 路径（live 计算）：附加合计字段，既有字段仍在。"""
        await _create_share(client, amount=80)
        await _create_share(client, staff_name="李帮工", amount=20.5)
        res = await client.get(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["status"] == "open"
        assert data["helper_shares_total"] == pytest.approx(100.5)
        assert data["helper_shares_count"] == 2
        # 既有字段不被改动/移除（只追加）
        for key in ("date", "total_sales", "total_payments", "diff_amount"):
            assert key in data

    async def test_closed_detail_includes_helper_shares(self, client):
        """closed 路径（快照回显）：同样附加实时合计，不影响快照字段。"""
        await _create_share(client, amount=66.6)
        res_close = await client.post(
            f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close"
        )
        assert res_close.status_code == 200
        res = await client.get(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["status"] == "closed"
        assert data["helper_shares_total"] == pytest.approx(66.6)
        assert data["helper_shares_count"] == 1
        # 分账不参与日结金额口径：关闭金额与无分账时一致（总销售为 0）。
        assert data["total_sales"] == 0.0
        assert data["diff_amount"] == 0.0

    async def test_empty_day_detail_zero(self, client):
        res = await client.get("/api/v1/pos/daily-settlement/2020-01-01")
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["helper_shares_total"] == 0.0
        assert data["helper_shares_count"] == 0

    async def test_shares_do_not_enter_expenses(self, client, db_session):
        """防双计红线：分账不写 expenses（记录型，不动费用/资金流）。"""
        from sqlalchemy import select

        from app.models.expense import Expense

        await _create_share(client, amount=80)
        async with db_session() as session:
            rows = (
                (
                    await session.execute(
                        select(Expense).where(Expense.merchant_id == uuid.UUID(TEST_MERCHANT_ID))
                    )
                )
                .scalars()
                .all()
            )
        assert rows == []

    async def test_no_helper_share_rows_leak_between_merchants(self, client, db_session):
        """底层隔离：A 商户的分账行不会出现在 B 商户查询（db 层再验一次）。"""
        from sqlalchemy import select

        data = await _create_share(client, amount=42)
        async with db_session() as session:
            row = await session.get(HelperShare, uuid.UUID(data["id"]))
            assert row is not None
            assert row.merchant_id == uuid.UUID(TEST_MERCHANT_ID)
            others = (
                (
                    await session.execute(
                        select(HelperShare).where(
                            HelperShare.merchant_id == uuid.UUID(OTHER_MERCHANT_ID)
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert others == []
