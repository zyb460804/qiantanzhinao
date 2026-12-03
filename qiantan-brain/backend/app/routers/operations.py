"""经营管理 API — 报损/临期清货/客户赊账档案/数据导出。

覆盖规格文档 sections 4.4, 4.8, 4.12, 4.19。
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.idempotency import short_idem_key
from app.core.pagination import sanitize_limit, sanitize_page
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.timezone import cst_day_bounds_utc, cst_today, utc_now
from app.database import get_db
from app.models.accounts import CustomerCreditProfile, CustomerReceivable
from app.models.audit import AuditLog
from app.models.batch import BatchLifecycle
from app.models.inventory import InventoryRecord
from app.models.loyalty import LoyaltyLedger
from app.models.merchant import Merchant
from app.models.pos import Payment, SaleOrder
from app.models.preorder import Preorder
from app.models.product import ProductCategory
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse, DecimalNum
from app.services.accounts_service import get_customer_balance, record_customer_receivable
from app.services.batch import consume_batches_fifo_costed


_PHONE_PATTERN = re.compile(r"^(?:\+?86[\-\s]?)?1[3-9]\d{9}$|^0\d{2,3}-?\d{7,8}$")


class ClearancePromotionRequest(BaseModel):
    promotion_price: DecimalNum = Field(gt=0, le=100000)
    start_at: datetime | None = None
    end_at: datetime | None = None


class WasteRecordRequest(BaseModel):
    """报损请求 schema — 协议错误（非数字/缺字段/非法 UUID）→ 422。

    quantity 不加 gt=0：负数/零是业务语义错误，走路由显式校验返回
    400 中文报错（保持既有 API 契约），而非 Pydantic 的 422。
    """

    product_id: int
    sku_id: uuid.UUID | None = None
    quantity: DecimalNum
    unit: str | None = Field(default=None, max_length=20)
    reason: str = "其他"
    notes: str | None = Field(default=None, max_length=500)
    photos: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=64)


class CustomerRepayRequest(BaseModel):
    """客户回款请求 schema — 非数字金额/缺字段 → 422；负数/零金额 → 路由 400。"""

    customer_name: str = Field(max_length=50)
    amount: DecimalNum
    note: str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=64)


class CreditProfileUpsertRequest(BaseModel):
    """信用档案 upsert 请求 schema。

    负额度/负账期是业务语义错误 → 路由显式 400 中文报错（不用 ge=0，
    那会变成 422，破坏既有契约）。更新路径用 model_fields_set 区分
    「未传字段」与「显式传 false/null」，保持原 body:dict 部分更新语义。
    """

    customer_name: str = Field(max_length=50)
    credit_limit: DecimalNum | None = None
    default_credit_days: int | None = None
    is_blocked: bool = False
    block_reason: str | None = Field(default=None, max_length=200)
    notes: str | None = None


class CreditCheckRequest(BaseModel):
    """赊账信用检查请求 schema — 非数字金额/缺字段 → 422。"""

    customer_name: str = Field(max_length=50)
    amount: DecimalNum


def _naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.replace(tzinfo=None)


router = APIRouter(prefix="/api/v1/ops", tags=["operations"])

# 报损原因字典
WASTE_REASONS = [
    "腐烂",
    "碰伤",
    "脱水",
    "过熟",
    "顾客挑拣损坏",
    "试吃",
    "赠送",
    "称重误差",
    "盘点差异",
    "供应商质量问题",
    "冷柜故障",
    "临期未售完",
    "其他",
]


# ═══════════════════════════════════════════════════════════
# 报损记录 (section 4.12)
# ═══════════════════════════════════════════════════════════


@router.get("/waste-reasons", response_model=AnyResponse)
async def list_waste_reasons():
    """Return standard waste reason list for UI picker."""
    return {"code": 0, "data": WASTE_REASONS}


async def _find_inventory_by_idempotency_key(
    db: AsyncSession, merchant_id: uuid.UUID, key: str
) -> InventoryRecord | None:
    """按幂等键回查库存流水（唯一约束 uq_inventory_idempotency_per_merchant）。"""
    return (
        await db.execute(
            select(InventoryRecord).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.idempotency_key == key,
            )
        )
    ).scalar_one_or_none()


def _waste_idempotent_replay(record: InventoryRecord) -> dict:
    """幂等键命中已存在流水：返回原记录语义（200），不重复扣库存、不重复审计。"""
    return {
        "code": 0,
        "message": "重复报损请求：幂等键已存在，已返回原报损记录（未重复扣库存）",
        "data": {"record_id": str(record.id), "consumed": float(abs(record.quantity))},
    }


@router.post("/waste", response_model=AnyResponse)
async def record_waste(
    body: WasteRecordRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("record_waste")),
):
    """Record waste/loss: deduct from FIFO batches, write inventory ledger.

    Body: {product_id, sku_id?, quantity, unit, reason, notes?, photos?}
    """
    product_id = body.product_id
    sku_id = body.sku_id
    quantity = body.quantity
    reason = body.reason
    # B-F01（QA 2026-10-10）：报损备注净化（此前 <script> 载荷随 notes 原样
    # 落库并进对账/导出），与 catalog/费用同款净化链。
    notes = _sanitize_display_name(body.notes)
    photos = body.photos or ""
    # 自动幂等键：short_idem_key 压缩到 64 字符列宽内（V1-M4——原拼接
    # "waste:{uuid36}:{pid}:{ts}" 达 66 字符，PG 直接拒写 INSERT）。
    # 微秒级时戳保证同秒多次报损不互撞（秒级会吞掉同秒第二笔报损）。
    idempotency_key = body.idempotency_key or short_idem_key(
        "waste", merchant.id, product_id, int(utc_now().timestamp() * 1_000_000)
    )

    if photos:
        notes = f"{notes} [照片: {photos}]" if notes else f"[照片: {photos}]"

    if quantity <= 0:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail="报损数量必须大于0",
        )
    if reason not in WASTE_REASONS:
        raise HTTPException(status_code=400, detail=f"无效报损原因: {reason}")

    # QA2-04：日结锁 —— 报损事件时间取服务端 utc_now()，所属 CST 业务日即
    # cst_today()，该日已 closed → 409 拒写。口径与 pos._check_settlement_locked
    # 完全一致（直接复用同一函数，含 reopen 后放行的语义）。
    from app.routers.pos import _check_settlement_locked

    await _check_settlement_locked(db, merchant.id)

    # 幂等预检：客户端重试同 idempotency_key 时直接返回原记录，
    # 避免二次 FIFO 扣库存。并发竞态由唯一约束 + 下方 commit 捕获兜底。
    if body.idempotency_key:
        existing = await _find_inventory_by_idempotency_key(db, merchant.id, body.idempotency_key)
        if existing is not None:
            if existing.event_type != "waste":
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已被其他库存流水占用，请更换",
                )
            return _waste_idempotent_replay(existing)

    product = await db.get(ProductCategory, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")

    # FIFO consume for waste（成本化：V1-M3——原 consume_batches_fifo 丢弃
    # total_cost，报损流水 unit_cost/total_amount 恒空，报损分析与导出的
    # waste_cost 恒 0。语义与 POS 销售路径一致：全部被消费批次均有成本时
    # 记加权均价与实际 FIFO 成本，任一批次缺成本则置 None（不猜成本））。
    consumption = await consume_batches_fifo_costed(
        db,
        merchant.id,
        product_id,
        quantity,
        sku_id=sku_id,
        # RA-03：开启无主批次回退 —— 语音/POS 兜底路径产生的批次 sku_id=NULL，
        # 带 sku_id 报损时按 sku 过滤恒「可用 0」误 409；与 POS/语音/盘点/
        # offline 同口径（QA2-02 修复清单的"全路径"补漏）。
        fallback_to_unowned=True,
    )
    consumed = consumption["quantity"]
    if consumed < quantity:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.INSUFFICIENT_STOCK,
            detail=f"库存不足，报损需要{float(quantity)}{product.unit}，可用{float(consumed)}{product.unit}",
        )
    unit_cost = (
        (consumption["total_cost"] / consumed).quantize(Decimal("0.01"))
        if consumed > 0 and consumption["missing_cost_quantity"] == 0
        else None
    )

    record = InventoryRecord(
        merchant_id=merchant.id,
        product_id=product_id,
        sku_id=sku_id,
        quantity=-quantity,
        unit=body.unit or product.unit,
        unit_cost=unit_cost,
        total_amount=consumption["total_cost"] if unit_cost is not None else None,
        event_type="waste",
        event_time=utc_now(),
        source="manual",
        notes=f"{reason}: {notes}" if notes else reason,
        idempotency_key=idempotency_key,
    )
    db.add(record)

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="record_waste",
            target_table="inventory_records",
            target_id=str(record.id),
            after_data={
                "product_id": product_id,
                "quantity": float(quantity),
                "reason": reason,
                "notes": notes,
            },
            reason=reason,
            operator="merchant",
        )
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        # 并发重复提交同幂等键：唯一约束拦截（扣库存随事务一并回滚），
        # 回查原记录幂等返回，而不是向客户端抛 500。
        await db.rollback()
        existing = await _find_inventory_by_idempotency_key(db, merchant.id, idempotency_key)
        if existing is not None:
            if existing.event_type != "waste":
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已被其他库存流水占用，请更换",
                ) from exc
            return _waste_idempotent_replay(existing)
        raise
    return {
        "code": 0,
        "message": f"已记录{reason} {float(quantity)}{product.unit}",
        "data": {"record_id": str(record.id), "consumed": float(consumed)},
    }


@router.get("/waste", response_model=AnyResponse)
async def list_waste(
    page: int = 1,
    limit: int = 20,
    reason: str | None = None,
    start: date | None = None,
    end: date | None = None,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """List waste records with optional reason filter and CST business-day date range."""
    # P1-1 统一分页防护：此前 offset 按原始 limit 计算而查询取 min(limit,100)，
    # limit>100 时窗口错位；limit≤0 时 min(limit,100) 仍为负，SQLite 视作无
    # 上限泄全表。统一收口后 limit≤0 即 LIMIT 0（空列表），page<1 归 1。
    safe_limit = sanitize_limit(limit)
    page = sanitize_page(page)
    filters = [
        InventoryRecord.merchant_id == merchant.id,
        InventoryRecord.event_type == "waste",
        InventoryRecord.is_voided.is_(False),
    ]
    if reason:
        escaped_reason = reason.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(InventoryRecord.notes.like(f"{escaped_reason}%", escape="\\"))
    # start/end 按 CST 业务日切 event_time（DB 为 naive UTC，与 /pos/orders 同口径）
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    if start:
        filters.append(InventoryRecord.event_time >= cst_day_bounds_utc(start)[0])
    if end:
        filters.append(InventoryRecord.event_time < cst_day_bounds_utc(end)[1])
    offset = (page - 1) * safe_limit
    rows = (
        (
            await db.execute(
                select(InventoryRecord)
                .where(*filters)
                .order_by(InventoryRecord.event_time.desc())
                .offset(offset)
                .limit(safe_limit)
            )
        )
        .scalars()
        .all()
    )
    # 解析商品名：product_id 指向 product_categories（向后兼容，与 /inventory/current 一致）
    product_ids = {r.product_id for r in rows if r.product_id is not None}
    product_names = {}
    if product_ids:
        cat_rows = (
            (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
            .scalars()
            .all()
        )
        product_names = {c.id: c.name for c in cat_rows}
    return {
        "code": 0,
        "data": [
            {
                "record_id": str(r.id),
                "product_id": r.product_id,
                "product_name": product_names.get(r.product_id, f"商品{r.product_id}")
                if r.product_id is not None
                else None,
                "quantity": float(r.quantity),
                "unit": r.unit,
                "unit_cost": float(r.unit_cost) if r.unit_cost else None,
                "total_amount": float(r.total_amount) if r.total_amount else None,
                "notes": r.notes,
                "event_time": r.event_time.isoformat() if r.event_time else None,
            }
            for r in rows
        ],
    }


@router.get("/waste/analysis", response_model=AnyResponse)
async def waste_analysis(
    days: int = Query(default=30, ge=1, le=365),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Analyze waste by reason, product, and supplier over N days."""
    since = utc_now() - timedelta(days=days)

    # By reason
    reason_rows = (
        await db.execute(
            select(
                InventoryRecord.notes,
                func.sum(func.abs(InventoryRecord.quantity)),
                func.sum(func.abs(InventoryRecord.total_amount)),
            )
            .where(
                InventoryRecord.merchant_id == merchant.id,
                InventoryRecord.event_type == "waste",
                InventoryRecord.is_voided.is_(False),
                InventoryRecord.event_time >= since,
            )
            .group_by(InventoryRecord.notes)
            .order_by(func.sum(func.abs(InventoryRecord.total_amount)).desc())
        )
    ).all()

    # By product
    product_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                func.sum(func.abs(InventoryRecord.quantity)),
                func.sum(func.abs(InventoryRecord.total_amount)),
            )
            .where(
                InventoryRecord.merchant_id == merchant.id,
                InventoryRecord.event_type == "waste",
                InventoryRecord.is_voided.is_(False),
                InventoryRecord.event_time >= since,
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.sum(func.abs(InventoryRecord.total_amount)).desc())
            .limit(10)
        )
    ).all()

    product_ids = {p for p, _, _ in product_rows}
    product_names = {}
    if product_ids:
        cats = (
            (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
            .scalars()
            .all()
        )
        product_names = {c.id: c.name for c in cats}

    return {
        "code": 0,
        "data": {
            "period_days": days,
            "by_reason": [
                {"reason": r, "qty": float(q), "cost": float(c or 0)} for r, q, c in reason_rows
            ],
            "by_product": [
                {
                    "product_id": pid,
                    "product_name": product_names.get(pid, f"商品{pid}"),
                    "qty": float(q),
                    "cost": float(c or 0),
                }
                for pid, q, c in product_rows
            ],
        },
    }


# ═══════════════════════════════════════════════════════════
# 临期清货中心 (section 4.12)
# ═══════════════════════════════════════════════════════════


@router.get("/expiry/clearance", response_model=AnyResponse)
async def expiry_clearance(
    within_hours: int = Query(default=24, ge=1, le=168),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Return near-expiry items with suggested discount pricing."""
    # SQLite/MySQL legacy datetime columns are naive UTC values.
    now = utc_now().replace(tzinfo=None)
    threshold = now + timedelta(hours=within_hours)

    batches = (
        (
            await db.execute(
                select(BatchLifecycle)
                .where(
                    BatchLifecycle.merchant_id == merchant.id,
                    BatchLifecycle.remaining_qty > 0,
                    BatchLifecycle.expiry_date.isnot(None),
                    BatchLifecycle.expiry_date <= threshold,
                    # MOD-52：排除已过期批次——过期批次不能设置促销（end_at<start_at
                    # 必 400），列表里显示「剩余 -xh」并允许改价属口径错误
                    BatchLifecycle.expiry_date > now,
                    BatchLifecycle.status.in_(["sellable", "near_expiry"]),
                )
                .order_by(BatchLifecycle.expiry_date.asc())
            )
        )
        .scalars()
        .all()
    )

    product_ids = {b.product_id for b in batches}
    product_names = {}
    if product_ids:
        cats = (
            (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
            .scalars()
            .all()
        )
        product_names = {c.id: c.name for c in cats}

    # Get SKU prices for discount suggestions
    from app.models.catalog import ProductSKU

    sku_ids = {b.sku_id for b in batches if b.sku_id}
    sku_prices = {}
    if sku_ids:
        skus = (
            (await db.execute(select(ProductSKU).where(ProductSKU.id.in_(sku_ids)))).scalars().all()
        )
        sku_prices = {s.id: s.default_sale_price for s in skus}

    items = []
    for b in batches:
        expiry_date = b.expiry_date
        if expiry_date is None:
            continue
        hours_left = int((expiry_date - now).total_seconds() / 3600)
        risk = "high" if hours_left <= 8 else ("medium" if hours_left <= 24 else "low")
        current_price = sku_prices.get(b.sku_id) if b.sku_id is not None else None
        suggested_price = None
        if current_price:
            if risk == "high":
                suggested_price = float(current_price * Decimal("0.6"))
            elif risk == "medium":
                suggested_price = float(current_price * Decimal("0.8"))
        items.append(
            {
                "batch_id": str(b.id),
                "sku_id": str(b.sku_id) if b.sku_id else None,
                "product_id": b.product_id,
                "product_name": product_names.get(b.product_id, f"商品{b.product_id}"),
                "remaining_qty": float(b.remaining_qty),
                "hours_left": hours_left,
                "risk": risk,
                "current_price": float(current_price) if current_price is not None else None,
                "suggested_price": suggested_price,
                "promotion_price": float(b.promotion_price)
                if b.promotion_price is not None
                else None,
                "promotion_start_at": b.promotion_start_at.isoformat()
                if b.promotion_start_at
                else None,
                "promotion_end_at": b.promotion_end_at.isoformat() if b.promotion_end_at else None,
                "purchase_date": b.purchase_date.isoformat() if b.purchase_date else None,
                "expiry_date": expiry_date.isoformat(),
            }
        )

    return {"code": 0, "data": {"within_hours": within_hours, "count": len(items), "items": items}}


@router.post("/expiry/clearance/{batch_id}/promotion", response_model=AnyResponse)
async def set_clearance_promotion(
    batch_id: uuid.UUID,
    body: ClearancePromotionRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("change_price")),
):
    """Set a temporary promotion on one batch without changing SKU base price."""
    result = await db.execute(
        select(BatchLifecycle)
        .where(
            BatchLifecycle.id == batch_id,
            BatchLifecycle.merchant_id == merchant.id,
        )
        .with_for_update()
    )
    batch = result.scalar_one_or_none()
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    if batch.remaining_qty <= 0 or batch.status not in {"sellable", "near_expiry"}:
        raise HTTPException(status_code=400, detail="该批次已无可售库存")

    now = utc_now().replace(tzinfo=None)
    start_at = _naive_utc(body.start_at) or now
    end_at = _naive_utc(body.end_at) or batch.expiry_date
    if end_at is None:
        raise HTTPException(status_code=400, detail="批次没有过期时间，不能设置临期促销")
    if end_at <= start_at:
        raise HTTPException(status_code=400, detail="促销结束时间必须晚于开始时间")
    if batch.expiry_date and end_at > batch.expiry_date:
        raise HTTPException(status_code=400, detail="促销结束时间不能晚于批次过期时间")

    batch.promotion_price = body.promotion_price.quantize(Decimal("0.01"))
    batch.promotion_start_at = start_at
    batch.promotion_end_at = end_at
    await db.commit()
    return {
        "code": 0,
        "message": "已设置批次临期促销，不会修改常规售价",
        "data": {
            "batch_id": str(batch.id),
            "promotion_price": float(batch.promotion_price),
            "promotion_start_at": start_at.isoformat(),
            "promotion_end_at": end_at.isoformat(),
        },
    }


# ═══════════════════════════════════════════════════════════
# 客户赊账档案 (section 4.8)
# ═══════════════════════════════════════════════════════════


@router.get("/customers", response_model=AnyResponse)
async def list_customers(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12②：客户欠款全量读挂 credit_sale（cashier 可读，stocker/purchaser 不可）
    _perm=Depends(require_permission("credit_sale")),
):
    """List customers with balances, credit profiles, and overdue status."""
    from app.services.accounts_service import list_customer_balances

    balances = await list_customer_balances(db, merchant.id)

    # Pre-fetch all credit profiles in one query
    customer_names = [b["customer_name"] for b in balances]
    profiles = {}
    if customer_names:
        profile_rows = (
            (
                await db.execute(
                    select(CustomerCreditProfile).where(
                        CustomerCreditProfile.merchant_id == merchant.id,
                        CustomerCreditProfile.customer_name.in_(customer_names),
                    )
                )
            )
            .scalars()
            .all()
        )
        profiles = {p.customer_name: p for p in profile_rows}

    # Get last transaction date per customer in one grouped query.
    last_transactions: dict[str, datetime] = {}
    if customer_names:
        last_rows = (
            await db.execute(
                select(
                    CustomerReceivable.customer_name,
                    func.max(CustomerReceivable.created_at),
                )
                .where(
                    CustomerReceivable.merchant_id == merchant.id,
                    CustomerReceivable.customer_name.in_(customer_names),
                )
                .group_by(CustomerReceivable.customer_name)
            )
        ).all()
        last_transactions = {name: created_at for name, created_at in last_rows if created_at}

    # MOD-25：账龄锚定「最旧未结清赊账」（最早的未 settled charge 流水）——
    # 原实现 last_transaction 取该客户全部流水的 max(created_at)，回款（repay）
    # 也是流水：60 天前的老欠款只要昨天有部分回款，days_since 归零、逾期标记
    # 消失，账龄看板高危桶与「催一催」优先级随之失真。
    oldest_unpaid: dict[str, datetime] = {}
    if customer_names:
        oldest_rows = (
            await db.execute(
                select(
                    CustomerReceivable.customer_name,
                    func.min(CustomerReceivable.created_at),
                )
                .where(
                    CustomerReceivable.merchant_id == merchant.id,
                    CustomerReceivable.customer_name.in_(customer_names),
                    CustomerReceivable.direction == "charge",
                    CustomerReceivable.settled.is_(False),
                )
                .group_by(CustomerReceivable.customer_name)
            )
        ).all()
        oldest_unpaid = {name: created_at for name, created_at in oldest_rows if created_at}

    now = utc_now().replace(tzinfo=None)
    result = []
    for b in balances:
        customer_name = b["customer_name"]
        profile = profiles.get(customer_name)
        last_txn = _naive_utc(last_transactions.get(customer_name))

        overdue_days = 0
        default_days = (
            profile.default_credit_days
            if profile and profile.default_credit_days is not None
            else 30
        )
        # MOD-25：逾期天数按最旧未结清赊账起算；该字段缺失时回退到最近流水口径
        oldest_txn = _naive_utc(oldest_unpaid.get(customer_name))
        if b["balance"] > 0 and oldest_txn:
            days_since = (now - oldest_txn).days
            if days_since > default_days:
                overdue_days = days_since - default_days
        elif b["balance"] > 0 and last_txn:
            days_since = (now - last_txn).days
            if days_since > default_days:
                overdue_days = days_since - default_days

        credit_limit = float(profile.credit_limit) if profile and profile.credit_limit else None
        result.append(
            {
                "customer_name": customer_name,
                "balance": b["balance"],
                "last_transaction": last_txn.isoformat() if last_txn else None,
                # MOD-25：最旧未结清赊账日期（账龄锚点），前端可展示「最久欠了多久」
                "oldest_unpaid_date": oldest_txn.isoformat() if oldest_txn else None,
                "overdue_days": overdue_days,
                "is_overdue": overdue_days > 0,
                "credit_limit": credit_limit,
                "remaining_credit": round(credit_limit - b["balance"], 2)
                if credit_limit is not None
                else None,
                "is_blocked": profile.is_blocked if profile else False,
                "block_reason": profile.block_reason if profile and profile.is_blocked else None,
            }
        )

    return {"code": 0, "data": result}


@router.get("/customers/regulars", response_model=AnyResponse)
async def list_regular_customers(
    days: int = Query(30, ge=1, le=365, description="统计窗口（天）"),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12②：熟客消费/客单价聚合读挂 credit_sale
    _perm=Depends(require_permission("credit_sale")),
):
    """熟客雷达：聚合现结+赊账订单，识别常客、客单价与流失风险。

    数据源为 sale_orders.customer_name 非空的成交单（paid/credit/partial/partial_refund，
    净额=total-refunded）与 customer_receivables 流水；两者按客户名合并。
    """
    valid_status = ("paid", "credit", "partial", "partial_refund")
    since = utc_now().replace(tzinfo=None) - timedelta(days=days)

    sales_rows = (
        await db.execute(
            select(
                SaleOrder.customer_name,
                func.count(SaleOrder.id),
                func.sum(SaleOrder.total_amount - SaleOrder.refunded_amount),
                func.max(SaleOrder.created_at),
                func.min(SaleOrder.created_at),
            )
            .where(
                SaleOrder.merchant_id == merchant.id,
                SaleOrder.customer_name.is_not(None),
                SaleOrder.customer_name != "",
                SaleOrder.status.in_(valid_status),
            )
            .group_by(SaleOrder.customer_name)
        )
    ).all()

    recv_rows = (
        await db.execute(
            select(
                CustomerReceivable.customer_name,
                func.sum(
                    case(
                        (CustomerReceivable.direction == "charge", CustomerReceivable.amount),
                        else_=-CustomerReceivable.amount,
                    )
                ),
                func.sum(case((CustomerReceivable.direction == "charge", 1), else_=0)),
            )
            .where(
                CustomerReceivable.merchant_id == merchant.id,
            )
            .group_by(CustomerReceivable.customer_name)
        )
    ).all()

    stats: dict[str, dict] = {}
    now = utc_now().replace(tzinfo=None)
    for name, recv_balance, charge_count in recv_rows:
        stats[name] = {
            "customer_name": name,
            "order_count": 0,
            "total_spent": 0.0,
            "avg_order": 0.0,
            "credit_balance": float(recv_balance or 0),
            "credit_charge_count": int(charge_count or 0),
            "last_visit": None,
            "first_visit": None,
            "in_window": False,
        }

    for name, cnt, spent, last_at, first_at in sales_rows:
        entry = stats.setdefault(
            name,
            {
                "customer_name": name,
                "credit_balance": 0.0,
                "credit_charge_count": 0,
            },
        )
        last_naive = _naive_utc(last_at)
        first_naive = _naive_utc(first_at)
        entry.update(
            {
                "order_count": int(cnt or 0),
                "total_spent": float(spent or 0),
                "avg_order": round(float(spent or 0) / cnt, 2) if cnt else 0.0,
                "last_visit": last_naive.isoformat() if last_naive else None,
                "first_visit": first_naive.isoformat() if first_naive else None,
                "in_window": bool(last_naive and last_naive >= since),
            }
        )

    result = []
    for entry in stats.values():
        last_iso = entry.get("last_visit")
        days_since = (now - datetime.fromisoformat(last_iso)).days if last_iso else None
        order_count = entry.get("order_count", 0)
        # 流失预警：曾有复购（≥2 单）但最近 14 天未来
        entry["days_since_last_visit"] = days_since
        entry["at_risk"] = bool(days_since is not None and days_since >= 14 and order_count >= 2)
        entry["level"] = (
            "vip"
            if entry.get("total_spent", 0) >= 2000 or order_count >= 20
            else "regular"
            if order_count >= 3 or entry.get("credit_charge_count", 0) >= 3
            else "new"
        )
        result.append(entry)

    # 熟客集点回流（轻营销闭环）：loyalty_ledger 点数并入雷达响应，集点
    # 排行/收款徽标与雷达共用 customer_name 身份口径。ORM in_ 参数绑定；
    # 无集点记录的客户 points 恒 0，响应形状纯加法。
    loyalty_points: dict[str, int] = {}
    loyalty_names = list(stats.keys())
    if loyalty_names:
        ledger_rows = (
            (
                await db.execute(
                    select(LoyaltyLedger).where(
                        LoyaltyLedger.merchant_id == merchant.id,
                        LoyaltyLedger.customer_name.in_(loyalty_names),
                    )
                )
            )
            .scalars()
            .all()
        )
        loyalty_points = {row.customer_name: int(row.points) for row in ledger_rows}
    for entry in result:
        entry["points"] = loyalty_points.get(entry["customer_name"], 0)

    result.sort(key=lambda e: e.get("total_spent", 0), reverse=True)
    return {"code": 0, "data": result[:100]}


@router.get("/shift-summary", response_model=AnyResponse)
async def shift_summary(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """交接班对账快照：今日（CST）分渠道收款/退款/挂单/赊账汇总。

    帮工收摊或换班时一键核对现金箱与扫码台账；数据源 payments + sale_orders，
    与日结口径一致但不含成本侧（交接只对钱，不算账）。
    """
    # BUG-10：业务日按 CST 口径取（date.today() 依赖服务器本地时区，Docker
    # UTC 部署下 CST 0-8 点取到 UTC 昨日，交接班汇总整段错位一天）。
    business_day = cst_today()
    day_start, day_end = cst_day_bounds_utc(business_day)

    pay_rows = (
        await db.execute(
            select(
                Payment.method,
                Payment.status,
                func.count(Payment.id),
                func.sum(Payment.amount),
            )
            .where(
                Payment.merchant_id == merchant.id,
                Payment.created_at >= day_start,
                Payment.created_at < day_end,
            )
            .group_by(Payment.method, Payment.status)
        )
    ).all()

    order_rows = (
        await db.execute(
            select(SaleOrder.status, func.count(SaleOrder.id))
            .where(
                SaleOrder.merchant_id == merchant.id,
                SaleOrder.created_at >= day_start,
                SaleOrder.created_at < day_end,
                SaleOrder.status.in_(("paid", "credit", "held", "refunded", "partial_refund")),
            )
            .group_by(SaleOrder.status)
        )
    ).all()

    channel_names = {
        "cash": "现金",
        "wechat": "微信",
        "alipay": "支付宝",
        "card": "刷卡",
        "credit": "赊账",
    }
    channels: dict[str, dict] = {}
    refund_total = 0.0
    received_total = 0.0
    for method, status, cnt, amt in pay_rows:
        if status == "success":
            received_total += float(amt or 0)
        elif status == "refunded":
            refund_total += float(amt or 0)
        key = channel_names.get(method, method)
        entry = channels.setdefault(
            method, {"method": method, "label": key, "count": 0, "amount": 0.0, "refunded": 0.0}
        )
        if status == "success":
            entry["count"] += int(cnt or 0)
            entry["amount"] += float(amt or 0)
        elif status == "refunded":
            entry["refunded"] += float(amt or 0)

    order_counts = {status: int(cnt or 0) for status, cnt in order_rows}
    return {
        "code": 0,
        "data": {
            "date": business_day.isoformat(),
            "channels": sorted(channels.values(), key=lambda c: c["amount"], reverse=True),
            "received_total": round(received_total, 2),
            "refund_total": round(refund_total, 2),
            "net_total": round(received_total - refund_total, 2),
            "orders": {
                "paid": order_counts.get("paid", 0),
                "credit": order_counts.get("credit", 0),
                "held": order_counts.get("held", 0),
                "refunded": order_counts.get("refunded", 0) + order_counts.get("partial_refund", 0),
            },
        },
    }


@router.get("/customers/{customer_name}/ledger", response_model=AnyResponse)
async def customer_ledger(
    customer_name: str,
    limit: int = 50,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12②：逐笔赊账流水读挂 credit_sale
    _perm=Depends(require_permission("credit_sale")),
):
    """Get detailed ledger for a specific customer.

    总额/余额对该客户的全部流水全量聚合（与 get_customer_balance 同口径），
    items 明细只保留最近 limit 条——不能对分页截断后的子集求和，否则流水
    超过 limit 后余额失真，与 /accounts/customer-balance 各说各话。
    """
    # P1-1 统一分页防护：上限由 min(limit,200) 统一收到 100，另补 limit≤0
    # （此前 min(-5,200)=-5，SQLite 泄全量）。clamp 后 ≤0 即 LIMIT 0：items
    # 为空而总额/余额仍按全量聚合，信封结构不变。
    safe_limit = sanitize_limit(limit, default=50)
    totals = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                CustomerReceivable.direction == "charge",
                                CustomerReceivable.amount,
                            ),
                            else_=Decimal("0"),
                        )
                    ),
                    Decimal("0"),
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                CustomerReceivable.direction == "repay",
                                CustomerReceivable.amount,
                            ),
                            else_=Decimal("0"),
                        )
                    ),
                    Decimal("0"),
                ),
            ).where(
                CustomerReceivable.merchant_id == merchant.id,
                CustomerReceivable.customer_name == customer_name,
            )
        )
    ).one()
    total_charge = Decimal(str(totals[0] or 0))
    total_repay = Decimal(str(totals[1] or 0))

    rows = (
        (
            await db.execute(
                select(CustomerReceivable)
                .where(
                    CustomerReceivable.merchant_id == merchant.id,
                    CustomerReceivable.customer_name == customer_name,
                )
                .order_by(CustomerReceivable.created_at.desc())
                .limit(safe_limit)
            )
        )
        .scalars()
        .all()
    )

    items = []
    for r in rows:
        items.append(
            {
                "id": str(r.id),
                "direction": r.direction,
                "amount": float(r.amount),
                "note": r.note,
                "settled": r.settled,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )

    return {
        "code": 0,
        "data": {
            "customer_name": customer_name,
            "total_charge": float(total_charge),
            "total_repay": float(total_repay),
            "balance": float(total_charge - total_repay),
            "items": items,
        },
    }


@router.post("/customers/repay", response_model=AnyResponse)
async def customer_repay(
    body: CustomerRepayRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    """Record a customer repayment.

    并发与幂等（V2-H2，模式对齐供应商付款 accounts_service.record_supplier_payment）：

    - PG：``pg_advisory_xact_lock(hashtext('customer-repay:{merchant}:{name}'))``
      事务级串行化同商户同客户的并发回款——余额读与 amount<=balance 校验
      必须在锁内进行，否则两笔并发回款都读到同一余额、双双通过校验，
      余额被扣成负数。SQLite 单写者语义天然串行，跳过。
    - 幂等预检在锁后：并发同键回款串行化后，先到者先落库，后到者预检即
      命中重放（原实现预检缺位 + 键可为 NULL，网络重试会重复扣余额）。
    - 无客户端键时服务端生成非空确定性压缩键（short_idem_key）：NULL 不
      参与唯一约束比较，裸 NULL 无法兜底并发窗口。
    - commit 撞 (merchant_id, idempotency_key) 唯一约束（真正重叠的并发
      窗口）→ 回滚回查重放，不向客户端抛 500。
    """
    customer_name = (body.customer_name or "").strip()
    if not customer_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="客户名称不能为空",
        )
    amount = body.amount.quantize(Decimal("0.01"))
    if amount <= 0:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="回款金额必须大于0",
        )

    idempotency_key = body.idempotency_key or short_idem_key(
        "customer-repay", merchant.id, customer_name, int(utc_now().timestamp() * 1_000_000)
    )

    def _replay_response(new_balance: Decimal) -> dict:
        return {
            "code": 0,
            "message": "重复回款请求：幂等键已存在，已返回原回款结果（未重复扣减欠款）",
            "data": {"customer_name": customer_name, "new_balance": float(new_balance)},
        }

    async def _find_by_key(key: str) -> CustomerReceivable | None:
        return (
            await db.execute(
                select(CustomerReceivable).where(
                    CustomerReceivable.merchant_id == merchant.id,
                    CustomerReceivable.idempotency_key == key,
                )
            )
        ).scalar_one_or_none()

    # PG 事务级 advisory lock：串行化同商户同客户的并发回款（TOCTOU 防线）。
    _dialect = getattr(db.bind.dialect, "name", "") if db.bind is not None else ""
    if _dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"customer-repay:{merchant.id}:{customer_name}"},
        )

    # 幂等预检（锁后）：同键重试直接重放，不二次扣减余额。
    if body.idempotency_key:
        existing = await _find_by_key(body.idempotency_key)
        if existing is not None:
            if existing.direction != "repay":
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已被其他客户流水占用，请更换",
                )
            if existing.customer_name != customer_name or existing.amount != amount:
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已用于另一笔回款",
                )
            new_balance = await get_customer_balance(db, merchant.id, customer_name)
            return _replay_response(new_balance)

    # 余额校验（锁内重读：并发回款在锁上排队，后到者读到先到者提交后的余额）。
    current_balance = await get_customer_balance(db, merchant.id, customer_name)
    if current_balance <= 0:
        raise HTTPException(status_code=400, detail="该客户当前没有欠款")
    if amount > current_balance:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"回款金额不能超过当前欠款 ¥{float(current_balance):.2f}",
        )

    await record_customer_receivable(
        db,
        merchant_id=merchant.id,
        customer_name=customer_name,
        amount=amount,
        direction="repay",
        note=body.note or "手动回款",
        idempotency_key=idempotency_key,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        # 重叠并发窗口兜底：同键第二笔回款撞唯一约束（扣减随事务回滚），
        # 回查重放而不是向客户端抛 500。
        await db.rollback()
        existing = await _find_by_key(idempotency_key)
        if existing is not None:
            if existing.direction != "repay":
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已被其他客户流水占用，请更换",
                ) from exc
            if existing.customer_name != customer_name or existing.amount != amount:
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    detail="幂等键已用于另一笔回款",
                ) from exc
            new_balance = await get_customer_balance(db, merchant.id, customer_name)
            return _replay_response(new_balance)
        raise
    new_balance = await get_customer_balance(db, merchant.id, customer_name)
    return {
        "code": 0,
        "message": f"{customer_name} 已回款 ¥{float(amount)}",
        "data": {"customer_name": customer_name, "new_balance": float(new_balance)},
    }


# ═══════════════════════════════════════════════════════════
# 客户信用档案管理 (section 4.8)
# ═══════════════════════════════════════════════════════════


@router.get("/customers/{customer_name}/credit-profile", response_model=AnyResponse)
async def get_customer_credit_profile(
    customer_name: str,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12②：客户信用档案读挂 credit_sale
    _perm=Depends(require_permission("credit_sale")),
):
    """Get credit profile for a customer. Returns defaults if not configured."""
    profile = (
        await db.execute(
            select(CustomerCreditProfile).where(
                CustomerCreditProfile.merchant_id == merchant.id,
                CustomerCreditProfile.customer_name == customer_name,
            )
        )
    ).scalar_one_or_none()

    if not profile:
        return {
            "code": 0,
            "data": {
                "customer_name": customer_name,
                "credit_limit": None,
                "default_credit_days": None,
                "is_blocked": False,
                "block_reason": None,
                "notes": None,
                "is_default": True,
            },
        }

    return {
        "code": 0,
        "data": {
            "id": str(profile.id),
            "customer_name": profile.customer_name,
            "credit_limit": float(profile.credit_limit) if profile.credit_limit else None,
            "default_credit_days": profile.default_credit_days,
            "is_blocked": profile.is_blocked,
            "block_reason": profile.block_reason,
            "notes": profile.notes,
            "created_at": profile.created_at.isoformat() if profile.created_at else None,
        },
    }


@router.post("/customers/credit-profile", response_model=AnyResponse)
async def upsert_customer_credit_profile(
    body: CreditProfileUpsertRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    """Create or update a customer credit profile (§4.8).

    Body: {customer_name, credit_limit?, default_credit_days?, is_blocked?, block_reason?, notes?}
    """
    # B-F01（QA 2026-10-10）：客户名净化（同报损口径）；customer_name 兼作按名
    # 检索已有档案的键，净化即归一化，历史注入样本将无法命中（dev 库测试残留）。
    customer_name = _sanitize_display_name(body.customer_name)
    if not customer_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="客户名称不能为空",
        )

    # 业务校验：负额度/负账期直接拒绝（负账期会让所有欠款永远「未逾期」）。
    if body.credit_limit is not None and body.credit_limit < 0:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="信用额度不能为负数",
        )
    if body.default_credit_days is not None and body.default_credit_days < 0:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail="默认账期天数不能为负数",
        )

    profile = (
        await db.execute(
            select(CustomerCreditProfile).where(
                CustomerCreditProfile.merchant_id == merchant.id,
                CustomerCreditProfile.customer_name == customer_name,
            )
        )
    ).scalar_one_or_none()

    # model_fields_set = 请求里显式出现的字段，等价于原 body:dict 的
    # `if "x" in body` 部分更新语义：未传的字段保持原值不动。
    fields = body.model_fields_set
    if profile:
        # Update existing
        if "credit_limit" in fields:
            profile.credit_limit = body.credit_limit
        if "default_credit_days" in fields:
            profile.default_credit_days = body.default_credit_days
        if "is_blocked" in fields:
            profile.is_blocked = body.is_blocked
            if body.is_blocked:
                profile.block_reason = body.block_reason or "手动停赊"
            else:
                profile.block_reason = None
        if "notes" in fields:
            profile.notes = _sanitize_display_name(body.notes)
        action = "updated"
    else:
        profile = CustomerCreditProfile(
            merchant_id=merchant.id,
            customer_name=customer_name,
            credit_limit=body.credit_limit,
            default_credit_days=body.default_credit_days,
            is_blocked=body.is_blocked,
            block_reason=body.block_reason if body.is_blocked else None,
            # B-F01（QA 2026-10-10）：赊账档案备注净化
            notes=_sanitize_display_name(body.notes),
        )
        db.add(profile)
        action = "created"

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action=f"credit_profile_{action}",
            target_table="customer_credit_profiles",
            target_id=str(profile.id),
            after_data={
                "customer_name": customer_name,
                "credit_limit": float(profile.credit_limit) if profile.credit_limit else None,
                "is_blocked": profile.is_blocked,
            },
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": f"客户 {customer_name} 信用档案已{action == 'created' and '创建' or '更新'}",
        "data": {"id": str(profile.id), "customer_name": customer_name},
    }


@router.post("/customers/check-credit", response_model=AnyResponse)
async def check_customer_credit(
    body: CreditCheckRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    """Check if a customer can make a credit purchase (§4.8 停止赊账).

    Body: {customer_name, amount}
    Returns: {allowed, reason, current_balance, credit_limit, remaining_credit}
    """
    customer_name = (body.customer_name or "").strip()
    amount = body.amount
    if not customer_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="客户名称不能为空",
        )

    # Get current balance
    balance = await get_customer_balance(db, merchant.id, customer_name)

    # Get credit profile
    profile = (
        await db.execute(
            select(CustomerCreditProfile).where(
                CustomerCreditProfile.merchant_id == merchant.id,
                CustomerCreditProfile.customer_name == customer_name,
            )
        )
    ).scalar_one_or_none()

    credit_limit = float(profile.credit_limit) if profile and profile.credit_limit else None

    # 负/零金额无业务意义：显式拒绝。否则 remaining_credit 会随负金额反向
    # 增加，信用校验被绕过（allowed 恒真），任何负数金额都能「赊」。
    if amount <= 0:
        return {
            "code": 0,
            "data": {
                "allowed": False,
                "reason": "金额必须大于0",
                "current_balance": float(balance),
                "credit_limit": credit_limit,
                "remaining_credit": 0,
            },
        }

    # Check block
    if profile and profile.is_blocked:
        return {
            "code": 0,
            "data": {
                "allowed": False,
                "reason": profile.block_reason or "该客户已被停赊",
                "current_balance": float(balance),
                "credit_limit": credit_limit,
                "remaining_credit": 0,
            },
        }

    # Check credit limit
    if profile and profile.credit_limit is not None:
        remaining = profile.credit_limit - balance
        if amount > remaining:
            # 剩余额度可能已是负数：直接报「超出 ¥X」比「剩余 ¥-X」更好懂
            if remaining > 0:
                reason = f"超出信用额度，剩余可用 ¥{float(remaining)}"
            else:
                reason = f"已超出信用额度 ¥{float(abs(remaining))}"
            return {
                "code": 0,
                "data": {
                    "allowed": False,
                    "reason": reason,
                    "current_balance": float(balance),
                    "credit_limit": float(profile.credit_limit),
                    "remaining_credit": float(remaining),
                },
            }

    remaining_credit = None
    if profile and profile.credit_limit is not None:
        remaining_credit = float(profile.credit_limit - balance - amount)

    return {
        "code": 0,
        "data": {
            "allowed": True,
            "reason": None,
            "current_balance": float(balance),
            "credit_limit": credit_limit,
            "remaining_credit": remaining_credit,
        },
    }


# ═══════════════════════════════════════════════════════════
# 数据导出 (section 4.19)
# ═══════════════════════════════════════════════════════════


def _sanitize_csv_cell(v) -> str:
    """净化 CSV 单元格防公式注入：= / + / - / @ / \\t / \\r 前缀加单引号。

    CWE-1236：Excel/WPS 打开 CSV 时会执行以 =/+/-/@ 开头的公式，
    恶意 customer_name 如 =CMD(...) 可借此执行命令。
    在写入前对危险前缀加单引号转义，读取时由 Excel 自动忽略。

    负数（- 后紧跟数字或小数点）是合法业务数据，不转义。
    """
    s = str(v) if v is not None else ""
    if not s:
        return s
    # 负数（-50.0 / -.5）是合法数值，不转义
    if s[0] == "-" and len(s) > 1 and (s[1].isdigit() or s[1] == "."):
        return s
    if s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _rows_to_csv(headers: list[str], rows: list[list]) -> str:
    """生成 UTF-8 BOM CSV 字符串，供前端直接写文件分享。

    安全：每个单元格均经 _sanitize_csv_cell 净化，防 CSV 公式注入。
    """
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(headers)
    for row in rows:
        w.writerow([_sanitize_csv_cell(c) for c in row])
    return "﻿" + output.getvalue()


async def _aggregate_current_inventory_for_export(db: AsyncSession, merchant_id: uuid.UUID) -> list:
    """当前库存实时聚合（供 /ops/export/inventory）。

    口径来源：GET /inventory/current（app/routers/inventory.py
    get_current_inventory）——SUM(quantity) GROUP BY product_id、排除
    is_voided、加权均价 = Σ(成本×入库量)/Σ(入库量)，仅有出库的商品均价记 0。
    本地复制实现（inventory.py 的查询内联在路由函数里且含促销价等 UI 字段，
    导出只需 商品/当前库存/平均成本 三列），两处口径需同步维护。
    """
    agg_query = (
        select(
            InventoryRecord.product_id,
            func.coalesce(func.sum(InventoryRecord.quantity), 0).label("qty"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            InventoryRecord.quantity > 0,
                            InventoryRecord.unit_cost * InventoryRecord.quantity,
                        ),
                        else_=0,
                    )
                )
                / func.nullif(
                    func.sum(
                        case((InventoryRecord.quantity > 0, InventoryRecord.quantity), else_=0)
                    ),
                    0,
                ),
                0,
            ).label("avg_cost"),
        )
        .where(
            InventoryRecord.merchant_id == merchant_id,
            InventoryRecord.is_voided == False,  # noqa: E712
        )
        .group_by(InventoryRecord.product_id)
    )
    return list((await db.execute(agg_query)).all())


@router.get("/export/sales")
async def export_sales(
    start_date: date,
    end_date: date,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X11：导出含营收/实付/退款数据 — export_data 仅 owner/manager。
    _perm=Depends(require_permission("export_data")),
):
    """Export sales orders as JSON envelope {code:0, data:{rows, csv, filename}}.

    P0 修复：原返回 StreamingResponse CSV，前端 app.request 期待 {code:0} JSON
    信封，CSV 字符串落入 business_error 分支永远失败。改为 JSON 信封后前端
    可直接读 data.csv 落盘分享。

    口径修复：start/end_date 是摊主在 CST 日历上选的日期，created_at 落库为
    naive UTC —— 必须经 cst_day_bounds_utc 换算成 CST 业务日区间再比较
    （原 naive UTC 拼接会把 CST 0-8 点的订单漏出导出窗口，与全仓 CST 日界
    约定冲突，见 app/core/timezone.py 模块注释 / 审计 C4）。
    """
    day_start = cst_day_bounds_utc(start_date)[0]
    day_end = cst_day_bounds_utc(end_date)[1]

    orders = (
        (
            await db.execute(
                select(SaleOrder)
                .where(
                    SaleOrder.merchant_id == merchant.id,
                    SaleOrder.created_at >= day_start,
                    SaleOrder.created_at < day_end,
                )
                .order_by(SaleOrder.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    headers = ["订单号", "状态", "金额", "实付", "退款", "客户", "时间"]
    rows = [
        {
            "订单号": o.order_no,
            "状态": o.status,
            "金额": float(o.total_amount),
            "实付": float(o.paid_amount or 0),
            "退款": float(o.refunded_amount or 0),
            "客户": o.customer_name or "",
            "时间": o.created_at.isoformat() if o.created_at else "",
        }
        for o in orders
    ]
    return {
        "code": 0,
        "data": {
            "rows": rows,
            "csv": _rows_to_csv(headers, [[r[h] for h in headers] for r in rows]),
            "filename": f"sales_{start_date}_{end_date}.csv",
        },
    }


@router.get("/export/inventory")
async def export_inventory(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X11：导出含平均成本（进价敏感数据）— export_data 仅 owner/manager。
    _perm=Depends(require_permission("export_data")),
):
    """Export current inventory as CSV.

    修复（V6 导出口径）：原读 CurrentInventory 快照表 —— 该表生产路径零写入
    （仅 scripts/seed_data 写过），导出永远是空表/陈旧数据，与
    GET /inventory/current 的实时聚合互相矛盾。现改为与其同口径的
    InventoryRecord 实时聚合（见 _aggregate_current_inventory_for_export）。
    """
    rows = await _aggregate_current_inventory_for_export(db, merchant.id)

    product_ids = {r.product_id for r in rows}
    product_names = {}
    if product_ids:
        cats = (
            (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
            .scalars()
            .all()
        )
        product_names = {c.id: c.name for c in cats}

    headers = ["商品", "当前库存", "平均成本"]
    inv_rows = [
        {
            "商品": product_names.get(r.product_id, f"商品{r.product_id}"),
            "当前库存": float(r.qty),
            "平均成本": float(r.avg_cost) if r.avg_cost else "",
        }
        for r in rows
    ]
    return {
        "code": 0,
        "data": {
            "rows": inv_rows,
            "csv": _rows_to_csv(headers, [[r[h] for h in headers] for r in inv_rows]),
            "filename": "inventory.csv",
        },
    }


@router.get("/export/waste")
async def export_waste(
    start_date: date,
    end_date: date,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X11：导出含报损成本 — export_data 仅 owner/manager（与其他三个导出统一口径）。
    _perm=Depends(require_permission("export_data")),
):
    """Export waste records as CSV.

    口径修复（与 /export/sales 同病同治）：
    ① 日期参数按 CST 业务日换算（event_time 为 naive UTC）；
    ② 排除 is_voided —— 已撤销的报损流水批次已回滚（rollback_batch_on_void），
      仍导出会给摊主双重报损假象；全仓报表口径均排除作废记录。
    """
    day_start = cst_day_bounds_utc(start_date)[0]
    day_end = cst_day_bounds_utc(end_date)[1]

    rows = (
        (
            await db.execute(
                select(InventoryRecord)
                .where(
                    InventoryRecord.merchant_id == merchant.id,
                    InventoryRecord.event_type == "waste",
                    InventoryRecord.is_voided == False,  # noqa: E712
                    InventoryRecord.event_time >= day_start,
                    InventoryRecord.event_time < day_end,
                )
                .order_by(InventoryRecord.event_time.asc())
            )
        )
        .scalars()
        .all()
    )

    product_ids = {r.product_id for r in rows}
    product_names = {}
    if product_ids:
        cats = (
            (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
            .scalars()
            .all()
        )
        product_names = {c.id: c.name for c in cats}

    headers = ["商品", "数量", "单位", "成本", "原因", "时间"]
    waste_rows = [
        {
            "商品": product_names.get(r.product_id, f"商品{r.product_id}"),
            "数量": float(abs(r.quantity)),
            "单位": r.unit,
            "成本": float(r.total_amount) if r.total_amount else "",
            "原因": r.notes,
            "时间": r.event_time.isoformat() if r.event_time else "",
        }
        for r in rows
    ]
    return {
        "code": 0,
        "data": {
            "rows": waste_rows,
            "csv": _rows_to_csv(headers, [[r[h] for h in headers] for r in waste_rows]),
            "filename": f"waste_{start_date}_{end_date}.csv",
        },
    }


@router.get("/export/accounts")
async def export_accounts(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # X11：导出含供应商应付/客户应收账款 — export_data 仅 owner/manager。
    _perm=Depends(require_permission("export_data")),
):
    """Export supplier and customer balances as JSON envelope {code:0, data:{rows, csv, filename}}.

    与 /export/sales 等保持一致：前端 app.request 期待 {code:0} JSON 信封，
    原始 CSV 流会让小程序端 JSON.parse 失败（parse_error）。
    """
    from app.services.accounts_service import list_customer_balances, list_supplier_balances

    sup_rows = await list_supplier_balances(db, merchant.id)
    cust_rows = await list_customer_balances(db, merchant.id)

    rows = [
        {
            "类型": "供应商应付",
            "往来对象": r.get("name", r.get("supplier_id")),
            "当前欠款": float(r["balance"]),
        }
        for r in sup_rows
    ]
    rows += [
        {
            "类型": "客户应收",
            "往来对象": r["customer_name"],
            "当前欠款": float(r["balance"]),
        }
        for r in cust_rows
    ]

    headers = ["类型", "往来对象", "当前欠款"]
    return {
        "code": 0,
        "data": {
            "rows": rows,
            "csv": _rows_to_csv(headers, [[r[h] for h in headers] for r in rows]),
            "filename": "accounts.csv",
        },
    }


# ═══════════════════════════════════════════════════════════
# 预订留货单 (2026-10-30 新增：微信群「给我留两斤」结构化落库)
# 纯记录型：不扣库存不动资金，核销后走正常 POS 开单流程
# ═══════════════════════════════════════════════════════════

_PREORDER_STATUSES = (
    Preorder.STATUS_PENDING,
    Preorder.STATUS_FULFILLED,
    Preorder.STATUS_CANCELLED,
    Preorder.STATUS_EXPIRED,
)


class PreorderCreateRequest(BaseModel):
    customer_name: str = Field(max_length=50)
    phone: str | None = Field(default=None, max_length=20)
    sku_id: uuid.UUID | None = None
    item_name: str = Field(max_length=50)
    # MOD-87：数量上限 ≤10 万（与采购/语音口径一致）——无界 Decimal 落
    # Numeric(12,2) 在极端输入时 DB 溢出 → 500。下限不在此拦（路由保持
    # quantity<=0 → 400 的既有语义）。
    quantity: DecimalNum = Field(le=100000)
    unit: str | None = Field(default=None, max_length=10)
    price: DecimalNum | None = Field(default=None, gt=0, le=100000)
    note: str | None = Field(default=None, max_length=200)
    pickup_date: date | None = None  # 缺省 = 明天（CST）


def _preorder_row(p: Preorder) -> dict:
    return {
        "id": str(p.id),
        "customer_name": p.customer_name,
        "phone": p.phone,
        "sku_id": str(p.sku_id) if p.sku_id else None,
        "item_name": p.item_name,
        "quantity": float(p.quantity),
        "unit": p.unit,
        "price": float(p.price) if p.price is not None else None,
        "note": p.note,
        "pickup_date": p.pickup_date.isoformat(),
        "status": p.status,
        "fulfilled_at": p.fulfilled_at.isoformat() if p.fulfilled_at else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


@router.post("/preorders", response_model=AnyResponse)
async def create_preorder(
    body: PreorderCreateRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    # 文本净化：customer_name/item_name/note 与报损备注同款净化链
    # （此前未挂净化的写入口已被 QA 定型为必修项）
    customer = _sanitize_display_name(body.customer_name)
    item = _sanitize_display_name(body.item_name)
    note = _sanitize_display_name(body.note)
    if not customer:
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.PARAM_MISSING, detail="客户称呼不能为空"
        )
    if not item:
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.PARAM_MISSING, detail="商品名不能为空"
        )
    quantity = body.quantity
    if quantity is None or quantity <= 0:
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.QUANTITY_INVALID, detail="预订数量必须大于0"
        )
    phone_val = (body.phone or "").strip() or None
    if phone_val is not None and not _PHONE_PATTERN.fullmatch(phone_val):
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.BAD_REQUEST, detail="手机号或电话格式不正确"
        )
    pickup = body.pickup_date or (cst_today() + timedelta(days=1))
    if pickup < cst_today():
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.AMOUNT_INVALID, detail="取货日期不能早于今天"
        )
    if body.sku_id is not None:
        from app.models.catalog import ProductSKU

        sku = await db.get(ProductSKU, body.sku_id)
        if not sku or sku.merchant_id != merchant.id:
            raise HTTPException(status_code=404, detail="SKU不存在")
    p = Preorder(
        merchant_id=merchant.id,
        customer_name=customer,
        phone=phone_val,
        sku_id=body.sku_id,
        item_name=item,
        quantity=quantity,
        unit=(body.unit or "斤")[:10],
        price=body.price,
        note=note,
        pickup_date=pickup,
    )
    db.add(p)
    await db.commit()
    return {"code": 0, "data": _preorder_row(p)}


@router.get("/preorders", response_model=AnyResponse)
async def list_preorders(
    status: str | None = Query(default=None),
    pickup_date: date | None = Query(default=None),
    # MOD-39：窗口上限放宽到 365 天——原 90 天会让极旧待取单彻底不可见
    days: int | None = Query(default=None, ge=1, le=365),
    limit: int = Query(default=100, ge=1, le=100),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    if status is not None and status not in _PREORDER_STATUSES:
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.AMOUNT_INVALID, detail="无效的预订状态"
        )
    # 日期窗口与状态过滤在 Python 侧完成：摊主预订单量级为每周几十条，
    # 固定窗口拉取（500 条封顶）后内存过滤，语义与 SQL 过滤等价，
    # 查询形态保持单条静态 select（无动态组装）。
    if pickup_date is not None:
        cutoff = pickup_date
    elif days is not None:
        cutoff = cst_today() - timedelta(days=days)
    else:
        cutoff = cst_today() - timedelta(days=7)
    rows = (
        (
            await db.execute(
                select(Preorder)
                .where(Preorder.merchant_id == merchant.id, cutoff <= Preorder.pickup_date)
                .order_by(Preorder.pickup_date.asc(), Preorder.created_at.desc())
                .limit(500)
            )
        )
        .scalars()
        .all()
    )
    if status is not None:
        rows = [r for r in rows if r.status == status]
    if pickup_date is not None:
        rows = [r for r in rows if r.pickup_date == pickup_date]
    rows = rows[:limit]
    today = cst_today()
    return {
        "code": 0,
        "data": {
            "items": [_preorder_row(p) for p in rows],
            "today": today.isoformat(),
            "tomorrow": (today + timedelta(days=1)).isoformat(),
        },
    }


async def _get_own_preorder(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    preorder_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Preorder:
    # 主资源不存在（含跨商户越权探测）→ 404，与 aliases/N9 语义一致
    stmt = select(Preorder).where(
        Preorder.id == preorder_id,
        Preorder.merchant_id == merchant_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    p = (await db.execute(stmt)).scalar_one_or_none()
    if not p:
        raise HTTPException(status_code=404, detail="预订单不存在")
    return p


@router.post("/preorders/{preorder_id}/fulfill", response_model=AnyResponse)
async def fulfill_preorder(
    preorder_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    p = await _get_own_preorder(db, merchant.id, preorder_id, for_update=True)
    if p.status != Preorder.STATUS_PENDING:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="仅待取货的预订可核销",
        )
    p.status = Preorder.STATUS_FULFILLED
    p.fulfilled_at = utc_now()
    await db.commit()
    return {"code": 0, "data": _preorder_row(p)}


@router.post("/preorders/{preorder_id}/cancel", response_model=AnyResponse)
async def cancel_preorder(
    preorder_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    p = await _get_own_preorder(db, merchant.id, preorder_id, for_update=True)
    if p.status != Preorder.STATUS_PENDING:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="仅待取货的预订可取消",
        )
    p.status = Preorder.STATUS_CANCELLED
    await db.commit()
    return {"code": 0, "data": _preorder_row(p)}


@router.post("/preorders/expire-overdue", response_model=AnyResponse)
async def expire_overdue_preorders(
    before: date | None = Query(default=None),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("credit_sale")),
):
    """B-09：显式人工批量把「逾期未取」的 pending 预订单置 expired。

    产品决策（tests/test_preorders_api.py::test_overdue_stays_pending）：逾期不
    自动过期，摊主可能还要留货，由前端打逾期徽标、人工核销/取消。故不采用
    worker 自动扫描改状态（会推翻该决策）；本端点提供 STATUS_EXPIRED 的写入
    路径——此前该状态全仓无赋值、API 不可达，运营上无法清理陈年待取单。
    与 fulfill/cancel 同口径挂 credit_sale 权限；before 默认 CST 今日。
    """
    cutoff = before or cst_today()
    rows = (
        (
            await db.execute(
                select(Preorder).where(
                    Preorder.merchant_id == merchant.id,
                    Preorder.status == Preorder.STATUS_PENDING,
                    Preorder.pickup_date < cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    for p in rows:
        p.status = Preorder.STATUS_EXPIRED
    await db.commit()
    return {
        "code": 0,
        "data": {"expired": len(rows), "before": cutoff.isoformat()},
    }
