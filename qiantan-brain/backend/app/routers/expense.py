"""费用管理 + 月度利润报表 API (sections 4.19)."""

import uuid
from datetime import date
from datetime import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.export import export_csv
from app.core.security import get_current_merchant
from app.core.timezone import cst_month_bounds_utc, cst_today
from app.database import get_db
from app.models.expense import Expense, Invoice
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant

# QA-08：复用 catalog.py 的展示文本净化（剥离 <> " ' ` 等脚本/标签字符），
# 费用描述此前未净化，payload 原样落库并 API 原样回显。
from app.routers.catalog import _sanitize_display_name
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse


router = APIRouter(prefix="/api/v1/expenses", tags=["expenses"])

EXPENSE_CATEGORIES = {"rent", "utility", "labor", "fee", "other"}
EXPENSE_PAYMENT_METHODS = {"cash", "wechat", "bank_transfer"}
INVOICE_TYPES = {"electronic", "paper"}

# 费用金额上限：与 SKU 售价上限口径对齐（catalog.py "售价必须在 0 ~ 1000000
# 之间"），防止 1e9 级脏数据落库污染月报/利润统计（QA P2 修复）。
MAX_EXPENSE_AMOUNT = Decimal("1000000")


def _parse_month(month: str) -> tuple[int, int]:
    try:
        parsed = dt.strptime(month, "%Y-%m")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="月份格式必须为YYYY-MM") from exc
    if parsed.strftime("%Y-%m") != month:
        raise HTTPException(status_code=400, detail="月份格式必须为YYYY-MM")
    return parsed.year, parsed.month


@router.get("", response_model=AnyResponse)
async def list_expenses(
    start: date,
    end: date,
    category: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BUG-06：费用明细=成本口径（租金/人工金额），此前 cashier 等无权限员工
    # 可读全部费用。与月报同口径挂 view_profit（owner/manager 有，cashier 无）。
    _perm=Depends(require_permission("view_profit")),
):
    filters = [
        Expense.merchant_id == merchant.id,
        Expense.expense_date >= start,
        Expense.expense_date <= end,
    ]
    if category:
        filters.append(Expense.category == category)
    rows = (
        (
            await db.execute(
                select(Expense)
                .where(*filters)
                .order_by(Expense.expense_date.desc())
                # BUG-06：此前无上限全量返回，加 limit 防大区间全量拉取。
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "id": str(r.id),
                "category": r.category,
                "amount": float(r.amount),
                "description": r.description,
                "expense_date": r.expense_date.isoformat(),
            }
            for r in rows
        ],
    }


@router.post("", response_model=AnyResponse)
async def create_expense(
    body: dict,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("inventory_adjust")),
):
    try:
        amount = Decimal(str(body.get("amount", 0)))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="费用金额格式不正确",
        ) from exc
    # 金额区间约束 0 < x ≤ 1000000（与 SKU 售价口径一致）；422 与 SKU 的
    # 参数校验状态码对齐（原 400 → 422），中文报错直达前端。
    if not amount.is_finite() or not (Decimal("0") < amount <= MAX_EXPENSE_AMOUNT):
        raise BizHTTPException(
            status_code=422,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"费用金额必须在 0（不含）到 {MAX_EXPENSE_AMOUNT} 之间",
        )
    category = (body.get("category") or "").strip()
    if not category:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="费用分类不能为空",
        )
    if category not in EXPENSE_CATEGORIES:
        raise HTTPException(status_code=400, detail="无效费用分类")
    payment_method = body.get("payment_method")
    if payment_method is not None and payment_method not in EXPENSE_PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail="无效支付方式")
    # X15（QA 2026-10-04）：费用描述 ≤200 字（对齐 shares note 的 max_length=200
    # 口径，模型列即 String(200)；SQLite 动态类型不拦超长，此前 300 字描述
    # 200 落库）。净化只删字符不增长，按原值校验即可保证落库长度受控。
    description = body.get("description")
    if description is not None and len(str(description)) > 200:
        raise HTTPException(status_code=422, detail="费用描述不能超过 200 个字")
    try:
        expense_date = date.fromisoformat(body.get("expense_date", ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="费用日期格式必须为YYYY-MM-DD") from exc
    # P2-3 修复：费用日期不允许晚于今天（此前 2030-01-01 也能入账，污染月报）。
    # F7：改按 CST 业务「今天」判定（timezone.py 已标记本地 date.today() 废弃，
    # 与 shares/pos 的业务日判定同口径——本地时区非 UTC+8 时口径才可见差异）。
    if expense_date > cst_today():
        raise HTTPException(status_code=422, detail="费用日期不能晚于今天")
    # QA2-04：日结锁 —— expense_date 所属业务日已 closed → 409 拒写。
    # 口径与 pos._check_settlement_locked 完全一致（直接复用同一函数，含
    # reopen 后 status 变回 open 即放行的语义）。
    from app.routers.pos import _check_settlement_locked

    await _check_settlement_locked(db, merchant.id, expense_date)
    e = Expense(
        merchant_id=merchant.id,
        category=category,
        amount=amount,
        # QA-08：描述与 supplier contact/address 同款净化，杜绝存储型 XSS 原样落库
        description=_sanitize_display_name(description) or None,
        expense_date=expense_date,
        payment_method=payment_method,
    )
    db.add(e)
    await db.commit()
    await db.refresh(e)
    return {"code": 0, "data": {"id": str(e.id), "amount": float(e.amount)}}


@router.delete("/{expense_id}", response_model=AnyResponse)
async def delete_expense(
    expense_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BUG-06：删除与新增同为改写成本/利润口径，补挂与 create_expense 同款
    # inventory_adjust 权限（此前 cashier 可删任意费用改写月报净利）。
    _perm=Depends(require_permission("inventory_adjust")),
):
    e = await db.get(Expense, expense_id)
    if not e or e.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="费用不存在")
    # RA-07：日结锁 —— 删除与新增同为改写业务日口径（QA2-04 只盖了 POST）。
    # 按被删费用 expense_date 判定，closed → 409，reopen 后放行。
    from app.routers.pos import _check_settlement_locked

    await _check_settlement_locked(db, merchant.id, e.expense_date)
    await db.delete(e)
    await db.commit()
    return {"code": 0, "message": "费用已删除"}


# ═══ 月度利润报表 ═══


@router.get("/monthly-report", response_model=AnyResponse)
async def monthly_report(
    month: str = Query(description="YYYY-MM"),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # QA 2026-10-03：月报含收入/成本/净利等利润数据，此前未挂权限装饰器，
    # cashier 员工可越权读取。挂 require_permission("view_profit")
    # （owner/manager 有此权限，cashier 无 → 403）。
    _perm=Depends(require_permission("view_profit")),
):
    y, m = _parse_month(month)
    start = date(y, m, 1)
    if m == 12:
        end = date(y + 1, 1, 1)
    else:
        end = date(y, m + 1, 1)

    # Revenue — 直接从 SaleOrder 聚合（total - refund），不再依赖 DailySettlement。
    # 原口径只在手动日结后有收入数据，摊主不日结时月报收入恒为 0；改用订单源数据
    # 保证语音/POS 记账即可反映收入。cancelled 与 held 订单不计入收入（held 尚未
    # 完成交易，没有实际资金流入，计入会把挂单虚增为收入）。
    # 审计 C4：SaleOrder 的 created_at 为 naive UTC，月界按 CST 业务月切——把
    # CST 月初 00:00 换算成 naive UTC 再比较，否则 CST 月初 0-8 点的订单会串到
    # 上个月。Expense.expense_date 是 Date 列，无需换算。
    month_start, month_end = cst_month_bounds_utc(y, m)
    # P2-5 口径统一：月报 revenue 改从库存台账聚合（sale - refund，未作废）。
    # 此前按 SaleOrder 聚合，语音记账的销售不在订单表里 → 月报收入恒低于
    # 日报（实测日报 220.5 vs 月报 7.0）。台账同时覆盖语音与 POS，且天然
    # 排除挂单/取消（未产生库存流水）。CST 月界同前。
    ledger_rows = (
        await db.execute(
            select(
                InventoryRecord.event_type,
                func.coalesce(func.sum(InventoryRecord.total_amount), Decimal("0")),
            )
            .where(
                InventoryRecord.merchant_id == merchant.id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_type.in_(("sale", "refund")),
                InventoryRecord.event_time >= month_start,
                InventoryRecord.event_time < month_end,
            )
            .group_by(InventoryRecord.event_type)
        )
    ).all()
    ledger_by_type = {row[0]: row[1] for row in ledger_rows}
    revenue_row = (ledger_by_type.get("sale", Decimal("0"))) - (
        ledger_by_type.get("refund", Decimal("0"))
    )

    # Purchase cost — F2 口径修正：改按库存台账 InventoryRecord 聚合
    # （merchant + event_type='purchase' + is_voided=false + 当月 CST 窗口
    # SUM(total_amount)），与上方 revenue 收口同法。原 SupplierPayable 口径
    # 只覆盖走「采购建应付」流水的 POS 进货，语音进货不落应付 → 进货成本
    # 漏计、净利虚高；台账两渠道都覆盖。SupplierPayable 保留给应付对账
    # （应付/实付差额口径），不再充当利润表进货成本。
    purchase_row = (
        await db.execute(
            select(func.coalesce(func.sum(InventoryRecord.total_amount), Decimal("0"))).where(
                InventoryRecord.merchant_id == merchant.id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_type == "purchase",
                InventoryRecord.event_time >= month_start,
                InventoryRecord.event_time < month_end,
            )
        )
    ).scalar() or Decimal("0")

    # Expenses
    expenses_row = (
        await db.execute(
            select(func.coalesce(func.sum(Expense.amount), Decimal("0"))).where(
                Expense.merchant_id == merchant.id,
                Expense.expense_date >= start,
                Expense.expense_date < end,
            )
        )
    ).scalar() or Decimal("0")

    # By category
    expense_by_cat = (
        await db.execute(
            select(Expense.category, func.sum(Expense.amount))
            .where(
                Expense.merchant_id == merchant.id,
                Expense.expense_date >= start,
                Expense.expense_date < end,
            )
            .group_by(Expense.category)
        )
    ).all()

    # F8：帮工分账（记录型）当月合计 —— 只读附加，不动 net_profit 公式。
    # 合计按 F1 basis 分桶：fixed（元）直接求和；percent 逐条按「当日日结
    # total_sales × 比例」物化（closed 取快照、open 实时计算，
    # pos.helper_shares_breakdown 与 /shares、日结详情同一实现）。
    from app.models.helper_share import HelperShare
    from app.routers.pos import helper_shares_breakdown

    share_rows = (
        (
            await db.execute(
                select(HelperShare).where(
                    HelperShare.merchant_id == merchant.id,
                    HelperShare.share_date >= start,
                    HelperShare.share_date < end,
                )
            )
        )
        .scalars()
        .all()
    )
    shares = await helper_shares_breakdown(db, merchant.id, share_rows)
    shares_total = float(shares["helper_shares_total"])

    gross_profit = revenue_row - purchase_row
    net_profit = gross_profit - expenses_row

    return {
        "code": 0,
        "data": {
            "month": month,
            "revenue": float(revenue_row),
            "purchase_cost": float(purchase_row),
            "gross_profit": float(gross_profit),
            "expenses": float(expenses_row),
            "net_profit": float(net_profit),
            "expense_breakdown": [{"category": c, "amount": float(a)} for c, a in expense_by_cat],
            # F8 附加只读字段：分账是记录型对账数据，防双计不进净利（人工成本
            # 由 Expense(labor) 口径覆盖），文案供前端直出。
            "helper_shares_total": shares_total,
            "helper_shares_note": f"已分账 {shares_total:.2f} 元（记录型，未计入净利）",
        },
    }


@router.get("/export/monthly")
async def export_monthly(
    month: str = Query(),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # QA 2026-10-03 R2：导出月报（N2）与 monthly-report 同为利润口径数据出口，
    # 此前未挂权限装饰器，cashier 员工可越权导出费用/利润 CSV。与同文件
    # monthly_report 同款挂 require_permission("view_profit")
    # （owner/manager 有此权限，cashier 无 → 403）。
    _perm=Depends(require_permission("view_profit")),
):
    y, m = _parse_month(month)
    start = date(y, m, 1)
    end = date(y, m + 1, 1) if m < 12 else date(y + 1, 1, 1)

    # Get all expenses
    expenses = (
        (
            await db.execute(
                select(Expense)
                .where(
                    Expense.merchant_id == merchant.id,
                    Expense.expense_date >= start,
                    Expense.expense_date < end,
                )
                .order_by(Expense.expense_date)
            )
        )
        .scalars()
        .all()
    )

    # 走统一导出工具（审计顺手项）：UTF-8 BOM + 公式注入净化——描述等文本
    # 字段以 =/+/-/@ 开头时加单引号，防 Excel/WPS 把单元格解释成公式。
    # 月份信息已在文件名与 Content-Disposition 中。
    rows = [
        {
            "日期": e.expense_date.isoformat(),
            "类别": e.category,
            "金额": float(e.amount),
            "描述": e.description or "",
        }
        for e in expenses
    ]
    return StreamingResponse(
        iter([export_csv(rows, filename=f"monthly_report_{month}")]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=monthly_report_{month}.csv"},
    )


# ═══ 发票 ═══


@router.get("/invoices", response_model=AnyResponse)
async def list_invoices(
    start: date | None = None,
    end: date | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BE-014：发票明细含金额与供应商财务数据，与 list_expenses 同口径挂 view_profit。
    _perm=Depends(require_permission("view_profit")),
):
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    filters = [Invoice.merchant_id == merchant.id]
    # invoice_date 为 Date 列，直接按业务日期比较，无时区换算
    if start:
        filters.append(Invoice.invoice_date >= start)
    if end:
        filters.append(Invoice.invoice_date <= end)
    rows = (
        (
            await db.execute(
                select(Invoice)
                .where(*filters)
                .order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "id": str(i.id),
                "invoice_number": i.invoice_number,
                "supplier_name": i.supplier_name,
                "amount": float(i.amount),
                "tax_amount": float(i.tax_amount) if i.tax_amount else None,
                "invoice_date": i.invoice_date.isoformat(),
            }
            for i in rows
        ],
    }


@router.post("/invoices", response_model=AnyResponse)
async def create_invoice(
    body: dict,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("inventory_adjust")),
):
    invoice_number = (body.get("invoice_number") or "").strip()
    try:
        amount = Decimal(str(body.get("amount", 0)))
        tax_amount = (
            Decimal(str(body["tax_amount"])) if body.get("tax_amount") not in (None, "") else None
        )
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="发票金额或税额格式不正确",
        ) from exc
    if not invoice_number:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="发票号码不能为空",
        )
    invoice_type = body.get("invoice_type", "electronic")
    if invoice_type not in INVOICE_TYPES:
        raise HTTPException(status_code=400, detail="无效发票类型")
    if not amount.is_finite() or not (Decimal("0") < amount <= MAX_EXPENSE_AMOUNT):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"发票金额必须在 0（不含）到 {MAX_EXPENSE_AMOUNT} 之间",
        )
    if tax_amount is not None and (
        not tax_amount.is_finite() or tax_amount < 0 or tax_amount > amount
    ):
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="税额必须在0到发票金额之间",
        )
    try:
        invoice_date = date.fromisoformat(body.get("invoice_date", ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="发票日期格式必须为YYYY-MM-DD") from exc
    # BUG-11：发票日期禁未来（与 create_expense 同口径，防 2030 年脏数据污染对账）。
    if invoice_date > cst_today():
        raise HTTPException(status_code=422, detail="发票日期不能晚于今天")
    # BUG-11：supplier_name/file_url/notes 与 create_expense description 同款
    # 净化 + 限长（模型列 String(100)/String(500)/Text；净化只删字符不增长，
    # 按原值校验即可保证落库长度受控，防 PG DataError→500 与存储型 XSS）。
    supplier_name = body.get("supplier_name")
    if supplier_name is not None:
        if len(str(supplier_name)) > 100:
            raise HTTPException(status_code=422, detail="供应商名称不能超过 100 个字")
        supplier_name = _sanitize_display_name(str(supplier_name)) or None
    file_url = body.get("file_url")
    if file_url is not None:
        if len(str(file_url)) > 500:
            raise HTTPException(status_code=422, detail="发票文件地址不能超过 500 个字")
        file_url = _sanitize_display_name(str(file_url)) or None
    notes = body.get("notes")
    if notes is not None:
        if len(str(notes)) > 200:
            raise HTTPException(status_code=422, detail="发票备注不能超过 200 个字")
        notes = _sanitize_display_name(str(notes)) or None
    i = Invoice(
        merchant_id=merchant.id,
        invoice_number=invoice_number,
        invoice_type=invoice_type,
        supplier_name=supplier_name,
        amount=amount,
        tax_amount=tax_amount,
        invoice_date=invoice_date,
        file_url=file_url,
        notes=notes,
    )
    db.add(i)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="该发票号码已存在",
        ) from exc
    return {"code": 0, "data": {"id": str(i.id), "invoice_number": i.invoice_number}}
