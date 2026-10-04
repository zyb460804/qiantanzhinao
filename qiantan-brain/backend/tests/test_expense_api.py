"""财务费用、月报和发票输入边界回归测试。"""

import uuid
from decimal import Decimal

import pytest
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today


pytestmark = pytest.mark.asyncio


async def test_negative_expense_rejected(client):
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "rent",
            "amount": -1,
            "expense_date": "2026-07-12",
        },
    )
    # 金额区间约束（QA P2 修复）改用 422，与 SKU 售价校验状态码口径一致
    assert res.status_code == 422
    assert "费用金额必须在" in res.json()["detail"]


async def test_zero_expense_rejected_422(client):
    """金额为 0 不允许入账 → 422。"""
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "rent",
            "amount": 0,
            "expense_date": "2026-07-12",
        },
    )
    assert res.status_code == 422


async def test_expense_amount_over_cap_rejected_422(client):
    """1e9 / 1e13 级脏金额（QA 实测原版本可落库）→ 422 中文报错。"""
    for amount in (1_000_000_000, 10_000_000_000_000):
        res = await client.post(
            "/api/v1/expenses",
            json={
                "category": "rent",
                "amount": amount,
                "expense_date": "2026-07-12",
            },
        )
        assert res.status_code == 422, f"金额 {amount} 应被拒绝"
        assert "费用金额必须在" in res.json()["detail"]


async def test_expense_amount_just_over_cap_rejected_422(client):
    """上限边界外一点（1000000.01）→ 422。"""
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "rent",
            "amount": 1000000.01,
            "expense_date": "2026-07-12",
        },
    )
    assert res.status_code == 422


async def test_expense_amount_cap_boundary_accepted(client):
    """上限边界值 1000000 → 200 正常落库（与 SKU 售价上限口径对齐）。"""
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "rent",
            "amount": 1000000,
            "expense_date": "2026-07-12",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["amount"] == 1000000


async def test_non_numeric_expense_rejected_without_500(client):
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "rent",
            "amount": "not-money",
            "expense_date": "2026-07-12",
        },
    )
    assert res.status_code == 400


async def test_invalid_month_rejected_without_500(client):
    res = await client.get("/api/v1/expenses/monthly-report?month=2026-13")
    assert res.status_code == 400


async def test_invoice_tax_cannot_exceed_amount(client):
    res = await client.post(
        "/api/v1/expenses/invoices",
        json={
            "invoice_number": "INV-TAX",
            "amount": 100,
            "tax_amount": 101,
            "invoice_date": "2026-07-12",
        },
    )
    assert res.status_code == 400


async def test_duplicate_invoice_number_rejected_per_merchant(client):
    payload = {
        "invoice_number": "INV-001",
        "amount": 100,
        "invoice_date": "2026-07-12",
    }
    assert (await client.post("/api/v1/expenses/invoices", json=payload)).status_code == 200
    assert (await client.post("/api/v1/expenses/invoices", json=payload)).status_code == 409


async def test_invalid_expense_category_rejected(client):
    res = await client.post(
        "/api/v1/expenses",
        json={
            "category": "made-up",
            "amount": 10,
            "expense_date": "2026-07-12",
        },
    )
    assert res.status_code == 400


async def test_invalid_export_month_rejected_without_500(client):
    res = await client.get("/api/v1/expenses/export/monthly?month=bad")
    assert res.status_code == 400


# ------------------------------------------------------------------
# F2 口径修正：月报进货成本改按库存台账 InventoryRecord(purchase) 聚合
# （语音进货不落 SupplierPayable，原应付口径漏计 → 净利虚高）。
# ------------------------------------------------------------------


async def test_monthly_report_purchase_counts_voice_purchase(client):
    """语音进货（进了白菜20斤，三毛钱一斤 = 6 元）计入月报 purchase_cost。

    语音链路只落 InventoryRecord(purchase)、不落 SupplierPayable —— 原口径
    下这笔进货在月报里不可见，净利虚高 6 元。
    """
    parse = await client.post(
        "/api/v1/voice/parse-text",
        json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜20斤，三毛钱一斤"},
    )
    assert parse.status_code == 200, parse.text
    log_id = parse.json()["data"]["parsed"]["voice_log_id"]
    confirm = await client.post("/api/v1/voice/confirm", json={"voice_log_id": log_id})
    assert confirm.status_code == 200, confirm.text

    month = cst_today().strftime("%Y-%m")
    res = await client.get(f"/api/v1/expenses/monthly-report?month={month}")
    assert res.status_code == 200
    report = res.json()["data"]
    assert report["purchase_cost"] == pytest.approx(6.0)
    assert report["revenue"] == 0.0
    # 净利 = 0 - 6 = -6（原应付口径为 0，进货漏计）
    assert report["net_profit"] == pytest.approx(-6.0)


async def test_monthly_report_purchase_ignores_payable_only_rows(client, db_session):
    """应付口径切换回归：只有 SupplierPayable(purchase)、无台账流水的行不再计入
    purchase_cost（SupplierPayable 保留给应付对账，不充当利润表进货成本）。"""
    from app.core.timezone import utc_now
    from app.models.accounts import SupplierPayable
    from app.models.catalog import Supplier

    async with db_session() as session:
        supplier = Supplier(merchant_id=uuid.UUID(TEST_MERCHANT_ID), name="回归供应商")
        session.add(supplier)
        await session.flush()
        session.add(
            SupplierPayable(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                supplier_id=supplier.id,
                direction="purchase",
                amount=Decimal("999"),
                created_at=utc_now(),
            )
        )
        await session.commit()

    month = cst_today().strftime("%Y-%m")
    res = await client.get(f"/api/v1/expenses/monthly-report?month={month}")
    assert res.status_code == 200
    report = res.json()["data"]
    assert report["purchase_cost"] == 0.0
    assert report["net_profit"] == 0.0


# ------------------------------------------------------------------
# F8：月报追加 helper_shares_total（F1 分桶口径）与 helper_shares_note，
# 只读附加，不动 net_profit 公式。
# ------------------------------------------------------------------


async def _seed_today_order(db_session, total: str, order_no: str):
    """种当日一笔现金订单 + 对应库存台账流水。

    POS 实际写路径两者都落：SaleOrder 供日结 total_sales（percent 物化基数），
    InventoryRecord(sale) 供月报 revenue（P2-5 台账口径）。
    """
    from app.core.timezone import utc_now
    from app.models.inventory import InventoryRecord
    from app.models.pos import Payment, SaleOrder

    async with db_session() as session:
        order = SaleOrder(
            merchant_id=uuid.UUID(TEST_MERCHANT_ID),
            order_no=order_no,
            status="paid",
            total_amount=Decimal(total),
            paid_amount=Decimal(total),
        )
        session.add(order)
        await session.flush()
        session.add(
            Payment(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                order_id=order.id,
                method="cash",
                amount=Decimal(total),
                status="success",
            )
        )
        session.add(
            InventoryRecord(
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                product_id=1,
                quantity=Decimal("-1"),
                unit="斤",
                total_amount=Decimal(total),
                event_type="sale",
                event_time=utc_now(),
                # source 缺省为 "voice"——会被日结当渠道流水二次并入 gross，
                # POS 订单对应的台账行必须标 pos（与真实写路径一致）。
                source="pos",
            )
        )
        await session.commit()


async def test_monthly_report_helper_shares_readonly_fields(client, db_session):
    """fixed 20 元 + percent 10%（当日流水 150 → 15）→ helper_shares_total 35。

    红线：分账是记录型，不进 net_profit（人工成本由 Expense(labor) 覆盖，
    防双计）；note 文案直出供前端展示。
    """
    await _seed_today_order(db_session, "150", "f8-shares-order")
    assert (
        await client.post(
            "/api/v1/shares",
            json={"staff_name": "王帮工", "basis": "fixed", "amount": 20},
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/shares",
            json={
                "staff_name": "李帮工",
                "basis": "percent",
                "amount": 10,
                "share_date": cst_today().isoformat(),
            },
        )
    ).status_code == 200

    month = cst_today().strftime("%Y-%m")
    res = await client.get(f"/api/v1/expenses/monthly-report?month={month}")
    assert res.status_code == 200
    report = res.json()["data"]
    assert report["helper_shares_total"] == pytest.approx(35.0)  # 20 + 150×10%
    assert report["helper_shares_note"] == "已分账 35.00 元（记录型，未计入净利）"
    # 净利不受分账影响：收入 150 - 进货 0 - 费用 0 = 150
    assert report["revenue"] == pytest.approx(150.0)
    assert report["net_profit"] == pytest.approx(150.0)


async def test_monthly_report_helper_shares_zero_when_none(client):
    """无分账记录：附加字段为 0 / 文案为 0 元，不缺字段。"""
    month = cst_today().strftime("%Y-%m")
    res = await client.get(f"/api/v1/expenses/monthly-report?month={month}")
    assert res.status_code == 200
    report = res.json()["data"]
    assert report["helper_shares_total"] == 0.0
    assert report["helper_shares_note"] == "已分账 0.00 元（记录型，未计入净利）"


# ------------------------------------------------------------------
# F7：费用日期上界按 CST 业务「今天」判定（原 date.today() 依赖部署本地时区）。
# ------------------------------------------------------------------


async def test_expense_date_boundary_cst_today(client):
    """CST 今天可入账、CST 明天 422（本地时区非 UTC+8 时两口径才有可见差异）。"""
    today_body = {
        "category": "rent",
        "amount": 10,
        "expense_date": cst_today().isoformat(),
    }
    res = await client.post("/api/v1/expenses", json=today_body)
    assert res.status_code == 200, res.text

    from datetime import timedelta

    tomorrow = (cst_today() + timedelta(days=1)).isoformat()
    res2 = await client.post(
        "/api/v1/expenses",
        json={"category": "rent", "amount": 10, "expense_date": tomorrow},
    )
    assert res2.status_code == 422
