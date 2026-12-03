"""帮工日结分账 API（记录型，不动资金流）。

口径说明（重要 —— 防双计）：
  分账是「记账/对账」性质：日结时按固定额（fixed）或当日流水比例（percent）
  给帮工记一笔分成，供摊主对账。**不产生任何费用或资金流水**：
  - 不写 expenses 表 —— 人工成本口径已由 Expense(category="labor") 覆盖，
    月报/利润计算不读取 helper_shares；同一笔分成若再录 Expense(labor)
    会导致人工成本双计，二选一，不可两边都记；
  - 不动支付/应付/赊账等资金流表。

与日结锁的关系（口径与全库一致）：
  写前/删前调用共享守卫 ``settlement_guard.ensure_settlement_open`` ——
  该分账所属业务日（share_date）已 closed 则 409 拒绝，reopen 后放行，
  与 pos / voice / expense 的业务写入守卫同一套语义（含 TOCTOU 商户行锁）。

权限（依据 app/models/staff.py ROLE_PERMISSIONS 实测核实）：
  - manage_staff 仅 owner 持有（含 tenant/platform_admin 特例），若挂它则
    manager 无法记账，与「owner/manager 可写、cashier 403」的产品口径冲突；
  - view_profit：owner + manager 持有，cashier/purchaser/stocker 均无 ——
    与分账「供摊主对账」的利润可见性语义一致，故读 写 删统一挂 view_profit。
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.timezone import cst_today
from app.database import get_db
from app.models.helper_share import HelperShare
from app.models.merchant import Merchant
from app.models.staff import StaffMember
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse, DecimalNum
from app.services.settlement_guard import ensure_settlement_open


router = APIRouter(prefix="/api/v1/shares", tags=["shares"])


class HelperShareCreate(BaseModel):
    """创建分账请求 — 协议错误（缺字段/非法枚举/金额越界）由 Pydantic 422 拦截。"""

    staff_name: str = Field(min_length=1, max_length=50)
    staff_id: uuid.UUID | None = None
    # 缺省按 CST 今天（与日结业务日判定同口径）
    share_date: date | None = None
    basis: Literal["fixed", "percent"]
    # fixed=固定额（元）；percent=当日流水比例（百分数数值，如 10 表示 10%）
    amount: DecimalNum = Field(gt=0, le=1_000_000)
    note: str | None = Field(default=None, max_length=200)


def _share_data(s: HelperShare) -> dict:
    return {
        "id": str(s.id),
        "staff_id": str(s.staff_id) if s.staff_id else None,
        "staff_name": s.staff_name,
        "share_date": s.share_date.isoformat(),
        "basis": s.basis,
        "amount": float(s.amount),
        "note": s.note,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


@router.post("", response_model=AnyResponse)
async def create_helper_share(
    body: HelperShareCreate,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("view_profit")),
):
    # N7（QA 2026-10-03 R2）：percent 语义上限。percent 是百分数数值（10 = 10%），
    # 此前只有 fixed 口径的 1e6 上限（Pydantic gt=0, le=1_000_000），basis="percent"
    # 传 150 也落库成功（比例超 100% 即分走超过当日全部流水，脏数据污染对账与
    # 月报附加口径）。跨字段（basis × amount）语义分支放路由层而非 Pydantic 单
    # 字段校验；percent=100（全分）合法，0 由 gt=0 拦，fixed 维持 1e6 上限不变。
    if body.basis == "percent" and body.amount > 100:
        raise HTTPException(status_code=422, detail="分账比例不能超过 100%")
    # B-F01（QA 2026-10-10）：帮工姓名与备注净化（此前 XSS 载荷原样落库），
    # 与 catalog/费用同款净化链。
    staff_name = _sanitize_display_name(body.staff_name)
    if not staff_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="帮工姓名不能为空白",
        )
    share_date = body.share_date or cst_today()
    # 与费用口径一致（expense.py）：不允许晚于今天，防脏日期污染对账。
    if share_date > cst_today():
        raise HTTPException(status_code=422, detail="分账日期不能晚于今天")
    if body.staff_id is not None:
        staff = await db.get(StaffMember, body.staff_id)
        if staff is None or staff.merchant_id != merchant.id:
            raise HTTPException(status_code=404, detail="关联的帮工员工不存在")
    # 日结锁：该业务日已 closed → 409（与全库写入守卫同一口径）。
    await ensure_settlement_open(db, merchant.id, share_date)
    share = HelperShare(
        merchant_id=merchant.id,
        staff_id=body.staff_id,
        staff_name=staff_name,
        share_date=share_date,
        basis=body.basis,
        amount=body.amount,
        note=_sanitize_display_name(body.note) or None,
    )
    db.add(share)
    await db.commit()
    await db.refresh(share)
    return {"code": 0, "data": _share_data(share)}


@router.get("", response_model=AnyResponse)
async def list_helper_shares(
    day: date | None = Query(default=None, alias="date"),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("view_profit")),
):
    # 过滤口径：?date= 单日；?from=&to= 区间（单边给另一边）；都缺省 → 今天。
    if day is not None:
        start = end = day
    elif from_date is not None and to_date is not None:
        start, end = from_date, to_date
        if start > end:
            raise HTTPException(status_code=400, detail="起始日期不能晚于结束日期")
    elif from_date is not None:
        start = end = from_date
    elif to_date is not None:
        start = end = to_date
    else:
        start = end = cst_today()

    rows = (
        (
            await db.execute(
                select(HelperShare)
                .where(
                    HelperShare.merchant_id == merchant.id,
                    HelperShare.share_date >= start,
                    HelperShare.share_date <= end,
                )
                .order_by(HelperShare.share_date.desc(), HelperShare.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    # F1 口径修正：合计按 basis 分桶 —— fixed（元）与 percent（百分数）量纲
    # 不同不得混加（原 sum(amount) 把固定额与比例直接相加）。total =
    # fixed_total + percent_amount；percent 逐条按「当日日结 total_sales ×
    # 比例」物化（closed 取快照、open 实时计算，见 pos.day_settlement_total_sales）。
    from app.routers.pos import helper_shares_breakdown

    breakdown = await helper_shares_breakdown(db, merchant.id, rows)
    return {
        "code": 0,
        "data": {
            "items": [_share_data(r) for r in rows],
            "total": float(breakdown["helper_shares_total"]),
            "count": len(rows),
            "fixed_total": float(breakdown["fixed_total"]),
            "percent_items": breakdown["percent_items"],
            "percent_amount": float(breakdown["percent_amount"]),
        },
    }


@router.delete("/{share_id}", response_model=AnyResponse)
async def delete_helper_share(
    share_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("view_profit")),
):
    share = await db.get(HelperShare, share_id)
    # 跨商户防护：不存在与他商户的记录统一 404，不泄露存在性。
    if share is None or share.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="分账记录不存在")
    # 日结锁：删除与新增同为改写业务日口径，按被删记录的 share_date 判定。
    await ensure_settlement_open(db, merchant.id, share.share_date)
    await db.delete(share)
    await db.commit()
    return {"code": 0, "message": "分账记录已删除"}
