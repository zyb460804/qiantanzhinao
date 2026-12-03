"""POS sale, payment, refund, hold, and daily reconciliation APIs.

P0 新增（2026-07-12）:
- 组合支付：一笔订单多个支付方式
- 退款/退货：整单退款 + 单品退款，反向流水，可选退货入库
- 挂单/取单：挂起订单 → 取回继续 → 取消
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.idempotency import short_idem_key
from app.core.pagination import paged_envelope, sanitize_limit, sanitize_page
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.tenant_context import QuotaCheck
from app.core.timezone import cst_day_bounds_utc, cst_now, cst_today, utc_now
from app.database import get_db
from app.models.audit import AuditLog
from app.models.catalog import ProductSKU, ProductSpecification
from app.models.helper_share import HelperShare
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.payment import ChannelBillImport
from app.models.pos import DailySettlement, Payment, Reconciliation, SaleOrder, SaleOrderItem
from app.models.product import ProductCategory
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse
from app.schemas.pos import (
    CreateSaleOrderRequest,
    HoldOrderRequest,
    PaySaleOrderRequest,
    RefundOrderRequest,
    ResumeHeldOrderRequest,
)
from app.services.accounts_service import get_customer_balance, record_customer_receivable
from app.services.batch import (
    consume_batches_fifo_costed,
    return_to_batches,
)
from app.services.cogs import weighted_avg_purchase_costs
from app.services.loyalty import (
    earn_points_for_paid_order,
    redeem_points_for_order,
    reverse_points_for_refund,
)
from app.services.reconciliation import get_or_create_task, reconcile_task
from app.services.settlement_guard import ensure_settlement_open, lock_merchant_row
from app.services.sku_service import resolve_sku_id


router = APIRouter(prefix="/api/v1/pos", tags=["pos"])

logger = logging.getLogger(__name__)


class SettlementNumbers(TypedDict):
    # 净额口径：total_sales = 销售总额(gross) - 当日退款(refunds_total)；
    # total_payments 本身就是净额（退款流水为负向行，直接冲减渠道额）。
    total_sales: Decimal
    order_count: int
    # 自助单分摊（source=customer）：单量 + 销售额
    customer_order_count: int
    customer_sales: Decimal
    refunds_total: Decimal
    total_payments: Decimal
    cash_amount: Decimal
    wechat_amount: Decimal
    alipay_amount: Decimal
    card_amount: Decimal
    credit_amount: Decimal
    refund_amount: Decimal
    purchase_paid: Decimal
    purchase_new_debt: Decimal
    customer_repay: Decimal
    waste_cost: Decimal
    net_cash_flow: Decimal
    estimated_cogs: Decimal
    estimated_gross_profit: Decimal
    diff_amount: Decimal


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_order_no() -> str:
    # QA-44：单号前缀时间戳改用 CST 业务时刻——原 UTC 时间戳在 CST 0-8 点会
    # 落前一 UTC 日（POS20260921…，CST 业务日实为 09-22），展示位与业务日错位。
    # 唯一性不受影响：精度仍为毫秒（strftime 到秒 + 3 位毫秒）。
    now = cst_now()
    return f"POS{now.strftime('%Y%m%d%H%M%S')}{now.microsecond // 1000:03d}"


def _decimal_value(value: object | None) -> Decimal:
    """Normalize SQL aggregate values returned by different DB drivers."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _product_label(product_map: dict[int, ProductCategory], product_id: int | None) -> str:
    if product_id is None:
        return "未知商品（历史订单行缺少商品关联）"
    product = product_map.get(product_id)
    return product.name if product else f"商品{product_id}"


def _has_credit_payment():
    """关联子查询：该订单是否已有 method='credit' 的 Payment 流水。

    Fix 3 用它区分新旧口径 —— 落了 credit 流水的新订单按流水合计统计赊账，
    未落流水的存量赊账订单（credit Payment 行上线前创建）保留 total-paid 原口径。
    """
    return (
        select(Payment.id)
        .where(Payment.order_id == SaleOrder.id, Payment.method == "credit")
        .exists()
    )


def _order_data(order: SaleOrder, *, duplicate: bool = False) -> dict:
    return {
        "order_id": str(order.id),
        "order_no": order.order_no,
        "total_amount": float(order.total_amount),
        "paid_amount": float(order.paid_amount or 0),
        "refunded_amount": float(order.refunded_amount or 0),
        "discount_amount": float(order.discount_amount or 0),
        "status": order.status,
        "customer_name": order.customer_name,
        # 订单来源（pos/voice/customer）：POS 订单列表打「自助」标 & 报表分摊。
        "source": order.source or "pos",
        # QA 2026-10-03（P3 可观测性）：离线幂等键 client_id 回传，NULL 回 None。
        # 订单列表此前不回传，离线补传的订单无法在列表里对上本地单号。
        "client_id": str(order.client_id) if order.client_id else None,
        "duplicate": duplicate,
    }


def _held_order_data(order: SaleOrder, *, duplicate: bool = False) -> dict:
    """挂单响应体。duplicate=True 时 message 注明已存在（幂等重放既有挂单）。"""
    return {
        "code": 0,
        "message": "挂单已存在，返回既有挂单" if duplicate else "订单已挂起",
        "data": {
            "order_id": str(order.id),
            "order_no": order.order_no,
            "status": order.status,
            "total_amount": float(order.total_amount),
            "held_at": order.held_at.isoformat() if order.held_at else None,
            "duplicate": duplicate,
        },
    }


async def _find_held_order_by_client_id(
    db: AsyncSession, merchant_id: uuid.UUID, client_id: str | None
) -> SaleOrder | None:
    """查同商户同 client_id 的挂单态订单（X8 幂等回查专用）。"""
    if not client_id:
        return None
    return await db.scalar(
        select(SaleOrder).where(
            SaleOrder.merchant_id == merchant_id,
            SaleOrder.client_id == client_id,
            SaleOrder.status == "held",
        )
    )


def _require_product_id(item: SaleOrderItem, *, action: str = "处理订单") -> int:
    """Reject legacy/corrupt rows before an operation writes inventory."""
    if item.product_id is None:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"订单行 {item.id} 缺少商品关联，无法{action}，请联系管理员修复历史数据",
        )
    return item.product_id


async def _resolve_product_map(
    db: AsyncSession, product_ids: set[int]
) -> dict[int, ProductCategory]:
    if not product_ids:
        return {}
    products = (
        (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
        .scalars()
        .all()
    )
    return {p.id: p for p in products}


async def _resolve_sku_map(
    db: AsyncSession, merchant_id: uuid.UUID, sku_ids: set[uuid.UUID]
) -> dict[uuid.UUID, ProductSKU]:
    if not sku_ids:
        return {}
    skus = (
        (
            await db.execute(
                select(ProductSKU).where(
                    ProductSKU.merchant_id == merchant_id,
                    ProductSKU.id.in_(sku_ids),
                    ProductSKU.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return {sku.id: sku for sku in skus}


async def _resolve_spec_map(
    db: AsyncSession, merchant_id: uuid.UUID, spec_ids: set[uuid.UUID]
) -> dict[uuid.UUID, ProductSpecification]:
    """规格收银（V6）：批量解析下单行携带的规格。

    校验归属（商户）与可用性（活跃）；「规格是否挂在该行 SKU 上」在
    _create_order_items_and_consume 循环内逐行比对（请求行与规格的配对关系
    只有那里知道），此处不做。
    """
    if not spec_ids:
        return {}
    specs = (
        (
            await db.execute(
                select(ProductSpecification).where(
                    ProductSpecification.merchant_id == merchant_id,
                    ProductSpecification.id.in_(spec_ids),
                    ProductSpecification.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return {spec.id: spec for spec in specs}


# QA-13：单价上限与商品目录售价上限一致（catalog.py「售价必须在 0 ~ 1000000 之间」）。
# 此前 POS unit_price 只校验 >0，1e13 订单可创建（NUMERIC(12,2) 声明被 SQLite
# 动态类型忽略，存储无损，仅 API 缺上限）。
MAX_UNIT_PRICE = Decimal("1000000")


def _resolve_unit_price(
    request_price: float | Decimal | None,
    sku: ProductSKU | None,
    product_name: str,
    spec: ProductSpecification | None = None,
) -> Decimal:
    if request_price is not None:
        # QA2-14（B-207）：先按 catalog 同规则量化（ROUND_HALF_UP，2 位）再校验
        # 上限。量化源取请求值的浮点二进制真实值（Decimal(float(x))），与 catalog
        # 售价经 SQLite REAL 存储的有效舍入一致：999999.995→999999.99、
        # 999999.999→1000000.00（恰等于上限，不越限，与 catalog 同为放行）；
        # 量化后仍超上限（如 1000000.01）→ 422。修复前 HALF_EVEN 对 str 精确
        # 十进制量化把 .995 抬到 1e6 再放行，两端口舍入不一致且落单越限。
        try:
            raw = Decimal(float(request_price))
        except (ValueError, OverflowError):
            # 解析失败转 422：内部异常不链入响应（B904）
            raise BizHTTPException(
                status_code=422,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="售价格式不正确",
            ) from None
        if not raw.is_finite():
            raise BizHTTPException(
                status_code=422,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="售价格式不正确",
            )
        price = raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if price > MAX_UNIT_PRICE:
            raise BizHTTPException(
                status_code=422,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="售价必须在 0 ~ 1000000 之间",
            )
        return price
    if sku and sku.default_sale_price is not None:
        price = Decimal(sku.default_sale_price).quantize(Decimal("0.01"))
        # 规格收银（V6）：未显式报价时按「SKU 默认价 + 规格加价」计价。显式
        # 单价是摊主口中的成交价，不叠加 delta（防双重计价）。catalog 建规格
        # 已拦负最终价，这里再防御一道：叠加后非正数视为脏配置，拒绝下单。
        if spec is not None:
            price = (price + Decimal(str(spec.price_delta))).quantize(Decimal("0.01"))
            if price <= 0:
                raise BizHTTPException(
                    status_code=400,
                    biz_code=ErrorCode.AMOUNT_INVALID,
                    detail=f"{product_name}规格「{spec.name}」最终售价必须大于0",
                )
        return price
    raise BizHTTPException(
        status_code=400,
        biz_code=ErrorCode.AMOUNT_INVALID,
        detail=f"{product_name}尚未设置售价",
    )


async def _resolve_stock_quantity(
    db: AsyncSession,
    sku: ProductSKU | None,
    sku_id: uuid.UUID | None,
    product_name: str,
    quantity: Decimal,
    from_unit: str,
    *,
    conversions=None,
) -> tuple[Decimal, str]:
    """把下单数量换算到 SKU 基准单位（库存/批次以基准单位记账）。

    - 单位一致（或无 SKU 的历史商品）：原数量直接返回，保持旧行为。
    - 配置了单位换算：返回换算后数量与基准单位，按换算后数量扣库存。
    - 无换算且单位不一致：409 引导商户先在商品目录设置换算，
      绝不按错误口径扣库存。
    """
    if sku is None or sku_id is None or from_unit == sku.canonical_unit:
        return quantity, from_unit
    try:
        # A1 契约：convert_to_base_unit(session, sku_id, quantity, from_unit)
        # → (换算数量, 基准单位)；无可用换算规则时返回 None。
        from app.services.unit_conversion import convert_to_base_unit
    except ImportError:
        # 换算服务尚未部署：按「无换算」处理，走单位不匹配的拦截分支。
        conversion = None
    else:
        # A2-05：仅当循环前成功批量预取到换算规则时注入，跳过逐 item 的
        # session.get(ProductSKU) 与 2 次 select(UnitConversion)；否则（契约桩
        # / 降级场景）逐字走原 4 参数调用，行为不变。
        if conversions is not None:
            conversion = await convert_to_base_unit(
                db, sku_id, quantity, from_unit, sku=sku, conversions=conversions
            )
        else:
            conversion = await convert_to_base_unit(db, sku_id, quantity, from_unit)
    if conversion is not None:
        converted, base_unit = conversion
        return Decimal(str(converted)).quantize(Decimal("0.01")), base_unit or sku.canonical_unit
    raise BizHTTPException(
        status_code=409,
        biz_code=ErrorCode.STATE_CONFLICT,
        detail=(
            f"{product_name}下单单位({from_unit})与库存单位({sku.canonical_unit})不一致，"
            "需先在商品目录设置单位换算"
        ),
    )


async def _ensure_operator_permission(
    db: AsyncSession,
    merchant: Merchant,
    request: Request | None,
    permission: str,
) -> None:
    """运行期按操作者真实角色校验指定权限（对齐 require_permission 口径）。"""
    from app.models.staff import ROLE_PERMISSIONS
    from app.routers.staff import _resolve_operator_role

    role, _ = await _resolve_operator_role(db, merchant, request)
    perms = ROLE_PERMISSIONS.get(role, set())
    if permission not in perms:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"角色 {role} 无权限执行 {permission}",
        )


async def _check_price_override_permission(
    db: AsyncSession,
    merchant: Merchant | None,
    request: Request | None,
    request_price: float | Decimal | None,
    resolved_price: Decimal,
    sku: ProductSKU | None,
    spec: ProductSpecification | None,
) -> None:
    """手改 SKU 价格偏离默认价（含规格加价）时校验 change_price 权限。"""
    if request_price is None or sku is None or sku.default_sale_price is None:
        return
    if merchant is None:
        return
    expected = Decimal(sku.default_sale_price).quantize(Decimal("0.01"))
    if spec is not None:
        expected = (expected + Decimal(str(spec.price_delta))).quantize(Decimal("0.01"))
    if resolved_price != expected:
        await _ensure_operator_permission(db, merchant, request, "change_price")


async def _validate_customer_credit_allowed(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    customer_name: str | None,
    credit_amount: Decimal,
) -> None:
    """赊账前校验客户信用档案：停赊或超出信用额度一律拒绝（BE-021）。"""
    clean_name = (customer_name or "").strip()
    if not clean_name or credit_amount <= 0:
        return
    from app.models.accounts import CustomerCreditProfile

    profile = (
        await db.execute(
            select(CustomerCreditProfile).where(
                CustomerCreditProfile.merchant_id == merchant_id,
                CustomerCreditProfile.customer_name == clean_name,
            )
        )
    ).scalar_one_or_none()
    if profile is None:
        return
    if profile.is_blocked:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"客户「{clean_name}」已被停赊：{profile.block_reason or '请联系老板解冻'}",
        )
    if profile.credit_limit is not None:
        current_balance = await get_customer_balance(db, merchant_id, clean_name)
        if current_balance + credit_amount > profile.credit_limit:
            remaining = max(profile.credit_limit - current_balance, Decimal("0"))
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=(
                    f"客户「{clean_name}」超出信用额度（额度 ¥{float(profile.credit_limit):.2f}，"
                    f"当前欠款 ¥{float(current_balance):.2f}，可用 ¥{float(remaining):.2f}）"
                ),
            )


async def _create_order_items_and_consume(
    db: AsyncSession,
    order: SaleOrder,
    merchant_id: uuid.UUID,
    items: list,
    product_map: dict[int, ProductCategory],
    sku_map: dict[uuid.UUID, ProductSKU],
    spec_map: dict[uuid.UUID, ProductSpecification] | None = None,
    *,
    merchant: Merchant | None = None,
    request: Request | None = None,
) -> tuple[Decimal, list[SaleOrderItem]]:
    """Create order items, consume FIFO batches, write inventory records.

    Returns (gross_total, created_items).

    spec_map（V6 规格收银）：请求行 specification_id → ProductSpecification。
    规格必须挂在该行 sku 上（跨 SKU/无 sku 引用一律 400）；unit_price 缺省时
    按 SKU 默认价 + price_delta 计价，落单行与库存流水同带 specification_id。
    """
    gross_total = Decimal("0")
    created: list[SaleOrderItem] = []
    spec_map = spec_map or {}

    # A2-05：进入循环前按 id 集合一次性批量预取，消除逐 item 的
    # db.get(ProductSKU) 与 convert_to_base_unit 的 2 次 select(UnitConversion)。
    # 纯读优化：SKU 取值、换算因子、FIFO/COGS/金额计算逻辑一律不变。
    try:
        from app.services.unit_conversion import prefetch_conversions
    except ImportError:
        # 契约桩 / 降级场景：换算模块只暴露 4 参数 convert_to_base_unit、
        # 没有批量预取能力（也不接受新增 kw 参数），逐字退回原逐 item 查询
        # 路径，行为与改动前完全一致。
        conversions = None
        all_sku_map = None
    else:
        all_sku_map = {
            s.id: s
            for s in (
                await db.execute(
                    select(ProductSKU).where(
                        ProductSKU.merchant_id == merchant_id,
                        ProductSKU.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        }
        conversions = await prefetch_conversions(db, merchant_id)

    for request_item in items:
        product = product_map[request_item.product_id]
        sku_id = request_item.sku_id
        sku = sku_map.get(sku_id) if sku_id else None

        if sku_id is None:
            sku_id = await resolve_sku_id(db, merchant_id, product_id=request_item.product_id)
            if sku_id:
                sku = (
                    all_sku_map.get(sku_id)
                    if all_sku_map is not None
                    else await db.get(ProductSKU, sku_id)
                )

        quantity = Decimal(str(request_item.quantity)).quantize(Decimal("0.01"))
        # V6 规格收银：规格必须挂在所选 SKU 上（防跨商品规格注入改价）。
        spec = (
            spec_map.get(request_item.specification_id) if request_item.specification_id else None
        )
        if spec is not None and (sku_id is None or spec.sku_id != sku_id):
            raise HTTPException(
                status_code=400,
                detail=f"{product.name}规格「{spec.name}」不属于所选商品，请刷新重选",
            )
        unit_price = _resolve_unit_price(request_item.unit_price, sku, product.name, spec)
        await _check_price_override_permission(
            db, merchant, request, request_item.unit_price, unit_price, sku, spec
        )
        line_total = (quantity * unit_price).quantize(Decimal("0.01"))

        # 单位换算（A1）：库存/批次以 SKU 基准单位记账，先换算再校验、扣减
        stock_qty, stock_unit = await _resolve_stock_quantity(
            db,
            sku,
            sku_id,
            product.name,
            quantity,
            request_item.unit,
            conversions=conversions,
        )

        consumption = await consume_batches_fifo_costed(
            db,
            merchant_id,
            request_item.product_id,
            stock_qty,
            sku_id=sku_id,
            # QA2-02（B-202）：语音进货批次 sku_id=NULL，商户事后建档后按
            # 自有 SKU 下单此前恒 409「可售 0」。与 offline-sync/盘亏一致
            # 启用无主批次回退：sku 过滤不足时按 merchant+product 消耗差额。
            fallback_to_unowned=True,
        )
        consumed = consumption["quantity"]
        if consumed < stock_qty:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.INSUFFICIENT_STOCK,
                detail=f"{product.name}库存不足，需要{stock_qty}{stock_unit}，可售{consumed}{stock_unit}",
            )

        # 成本口径：total_cost 是该行消耗批次的成本。订单行按下单单位折算、
        # 库存流水按基准单位折算各自的单位成本（未换算时两者一致）。
        cost_complete = consumed > 0 and consumption["missing_cost_quantity"] == 0
        line_unit_cost = (
            (consumption["total_cost"] / quantity).quantize(Decimal("0.01"))
            if cost_complete and quantity > 0
            else None
        )
        ledger_unit_cost = (
            (consumption["total_cost"] / consumed).quantize(Decimal("0.01"))
            if cost_complete
            else None
        )
        order_item = SaleOrderItem(
            id=uuid.uuid4(),
            order_id=order.id,
            merchant_id=merchant_id,
            sku_id=sku_id,
            product_id=request_item.product_id,
            # V6 规格收银：成交规格随行落库（NULL=按 SKU 标准价）
            specification_id=spec.id if spec is not None else None,
            quantity=quantity,
            unit=request_item.unit,
            unit_price=unit_price,
            unit_cost=line_unit_cost,
            total_amount=line_total,
        )
        db.add(order_item)
        db.add(
            InventoryRecord(
                merchant_id=merchant_id,
                product_id=request_item.product_id,
                sku_id=sku_id,
                # 报表规格占比的流水维度；库存扣减口径仍按 SKU 总量
                specification_id=spec.id if spec is not None else None,
                quantity=-stock_qty,
                unit=stock_unit,
                unit_cost=ledger_unit_cost,
                unit_price=unit_price,
                total_amount=line_total,
                event_type="sale",
                event_time=utc_now(),
                source="pos",
                batch_label=consumption.get("batch_label"),
                notes=f"订单 {order.order_no}",
                # V5-C1: f"sale:{uuid}:{uuid}" 长 78 字符，超出
                # InventoryRecord.idempotency_key VARCHAR(64)，PG 全量直接 500。
                idempotency_key=short_idem_key("sale", order.id, order_item.id),
                client_id=order.client_id,
                client_reference=order.order_no,
            )
        )
        gross_total += line_total
        created.append(order_item)

    return gross_total, created


async def _apply_payments(
    db: AsyncSession,
    order: SaleOrder,
    merchant_id: uuid.UUID,
    payable: Decimal,
    payment_method: str | None,
    payments: list | None,
    customer_name: str | None,
) -> None:
    """Apply single or combined payments to an order."""
    now = utc_now()

    if payments:
        # 组合支付：先完整校验，再写支付与应收，避免半处理状态。
        normalized_payments = []
        total_paid = Decimal("0")
        allowed_methods = {"cash", "wechat", "alipay", "card", "credit"}
        for p in payments:
            amt = Decimal(str(p.amount)).quantize(Decimal("0.01"))
            if amt <= 0:
                raise BizHTTPException(
                    status_code=400,
                    biz_code=ErrorCode.AMOUNT_INVALID,
                    detail="每笔支付金额必须大于0",
                )
            if p.method not in allowed_methods:
                raise HTTPException(status_code=400, detail=f"不支持的支付方式: {p.method}")
            if p.method == "credit" and not (customer_name or "").strip():
                raise BizHTTPException(
                    status_code=400,
                    biz_code=ErrorCode.PARAM_MISSING,
                    detail="赊账订单必须填写客户名称",
                )
            normalized_payments.append((p.method, amt))
            total_paid += amt
        if abs(total_paid - payable) > Decimal("0.01"):
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=f"支付金额合计 {total_paid} 与应收 {payable} 不匹配",
            )
        credit_total = Decimal("0")
        for method, amt in normalized_payments:
            if method == "credit":
                credit_total += amt
        if credit_total > 0:
            await _validate_customer_credit_allowed(db, merchant_id, customer_name, credit_total)
        for method, amt in normalized_payments:
            payment = Payment(
                merchant_id=merchant_id,
                order_id=order.id,
                amount=amt,
                method=method,
                status="success",
                note=f"订单 {order.order_no} 组合支付",
            )
            db.add(payment)
        if credit_total > 0:
            # LOW(b) 修复：组合支付出现多条 credit 条目时，原先逐笔共用
            # f"sale-credit:{order.id}:credit" 会撞 CustomerReceivable 的
            # (merchant_id, idempotency_key) 唯一约束 → IntegrityError 500。
            # 改为按合计金额记一笔应收；Payment 流水仍逐笔保留。
            await record_customer_receivable(
                db,
                merchant_id=merchant_id,
                customer_name=(customer_name or "").strip(),
                amount=credit_total,
                direction="charge",
                sale_order_id=order.id,
                note=f"订单 {order.order_no} 赊账（组合支付）",
                idempotency_key=short_idem_key("sale-credit", order.id, "combo"),
            )
        order.paid_amount = total_paid
        order.status = "paid"
        order.paid_at = now
    elif payment_method == "credit":
        await _validate_customer_credit_allowed(db, merchant_id, customer_name, payable)
        order.status = "credit"
        # Fix 1: 纯赊账同步落一条 method="credit" 的 Payment 流水（status="success"，
        # 与组合支付路径口径一致），退款/日结链路才能按 Payment 行拾取赊账金额。
        # 注意不写 order.paid_amount —— 纯赊账订单 paid_amount 仍只表示真实回款，
        # /pay 回款依赖 remaining = total_amount - paid_amount。
        db.add(
            Payment(
                merchant_id=merchant_id,
                order_id=order.id,
                amount=payable,
                method="credit",
                status="success",
                note=f"订单 {order.order_no} 赊账",
            )
        )
        await record_customer_receivable(
            db,
            merchant_id=merchant_id,
            customer_name=customer_name or "",
            amount=payable,
            direction="charge",
            sale_order_id=order.id,
            note=f"订单 {order.order_no} 赊账",
            idempotency_key=f"sale-credit:{order.id}",
        )
    else:
        order.status = "paid"
        order.paid_amount = payable
        order.paid_at = now
        db.add(
            Payment(
                merchant_id=merchant_id,
                order_id=order.id,
                amount=payable,
                method=payment_method or "cash",
                status="success",
                note=f"订单 {order.order_no} 支付",
            )
        )


# ---------------------------------------------------------------------------
# 创建订单（含组合支付）
# ---------------------------------------------------------------------------


@router.post("/orders", response_model=AnyResponse)
async def create_sale_order(
    body: CreateSaleOrderRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _quota=Depends(QuotaCheck("api_calls")),
):
    """Create an idempotent POS order with single or combined payment."""
    has_credit = (not body.payments and body.payment_method == "credit") or any(
        p.method == "credit" for p in (body.payments or [])
    )
    if has_credit:
        await _ensure_operator_permission(db, merchant, request, "credit_sale")
    await ensure_settlement_open(db, merchant.id, cst_today())
    # QA-10/F-02：rollback 会 expire 实例（async 下再访问触发 MissingGreenlet），
    # 兜底回查统一用本地 merchant_id
    merchant_id = merchant.id
    if body.client_id:
        existing = await db.scalar(
            select(SaleOrder).where(
                SaleOrder.merchant_id == merchant.id,
                SaleOrder.client_id == body.client_id,
            )
        )
        if existing:
            return {"code": 0, "data": _order_data(existing, duplicate=True)}

    product_ids = {item.product_id for item in body.items}
    product_map = await _resolve_product_map(db, product_ids)
    missing = product_ids - set(product_map)
    if missing:
        raise HTTPException(status_code=400, detail=f"商品不存在: {sorted(missing)}")

    supplied_sku_ids = {item.sku_id for item in body.items if item.sku_id}
    sku_map = await _resolve_sku_map(db, merchant.id, supplied_sku_ids)
    if supplied_sku_ids - set(sku_map):
        raise HTTPException(status_code=400, detail="SKU不存在、已停用或不属于当前商户")

    # V6 规格收银：批量解析规格（商户归属 + 活跃校验），规格↔SKU 配对在
    # _create_order_items_and_consume 逐行比对。
    supplied_spec_ids = {item.specification_id for item in body.items if item.specification_id}
    spec_map = await _resolve_spec_map(db, merchant.id, supplied_spec_ids)
    if supplied_spec_ids - set(spec_map):
        raise HTTPException(status_code=400, detail="规格不存在、已停用或不属于当前商户")

    order = SaleOrder(
        merchant_id=merchant.id,
        order_no=_generate_order_no(),
        status="pending",
        client_id=body.client_id,
        # B-F01（QA 2026-10-10）：customer_name/note 走净化口径（此前原样落库，
        # XSS/CSV 公式串随订单进入 Web 端渲染与导出），与 catalog/费用同款。
        customer_name=_sanitize_display_name(body.customer_name) or None,
        discount_amount=Decimal(str(body.discount_amount)).quantize(Decimal("0.01")),
        note=_sanitize_display_name(body.note) or None,
    )
    db.add(order)
    try:
        await db.flush()
    except IntegrityError:
        # QA-10/F-02：并发同 client_id 时唯一约束在 INSERT（flush）即触发，
        # 先于下方 commit 兜底；回滚后回查赢家订单按幂等重放返回
        await db.rollback()
        if body.client_id:
            existing = await db.scalar(
                select(SaleOrder).where(
                    SaleOrder.merchant_id == merchant_id,
                    SaleOrder.client_id == body.client_id,
                )
            )
            if existing:
                return {"code": 0, "data": _order_data(existing, duplicate=True)}
        raise

    gross_total, _ = await _create_order_items_and_consume(
        db,
        order,
        merchant.id,
        body.items,
        product_map,
        sku_map,
        spec_map,
        merchant=merchant,
        request=request,
    )

    if order.discount_amount > gross_total:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="优惠金额不能大于商品总额",
        )
    order.total_amount = (gross_total - order.discount_amount).quantize(Decimal("0.01"))

    # 熟客集点（轻营销闭环）：选熟客后用点抵扣 —— 事务内先扣点、重算应收，
    # 再走既有支付校验（金额上下限/组合支付合计），点数流水随订单同事务落库。
    # 赊账单在 schema 层已拒绝 deduct_points；这里只承接现收订单。
    loyalty_redemption = None
    if body.deduct_points and order.customer_name:
        loyalty_redemption = await redeem_points_for_order(
            db,
            merchant.id,
            order.customer_name,
            order.id,
            order.total_amount,
        )
        order.discount_amount = (order.discount_amount + loyalty_redemption["discount"]).quantize(
            Decimal("0.01")
        )
        order.total_amount = (gross_total - order.discount_amount).quantize(Decimal("0.01"))

    await _apply_payments(
        db,
        order,
        merchant.id,
        order.total_amount,
        payment_method=body.payment_method if not body.payments else None,
        payments=[type("P", (), {"method": p.method, "amount": p.amount})() for p in body.payments]
        if body.payments
        else None,
        customer_name=_sanitize_display_name(body.customer_name) or None,
    )

    # 收款成功按实付累点（赊账/挂单不累；与订单同事务 commit，重试幂等）
    loyalty_earned = None
    if order.status == "paid" and (order.customer_name or "").strip():
        loyalty_earned = await earn_points_for_paid_order(
            db, merchant.id, order.id, order.customer_name, order.paid_amount
        )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if body.client_id:
            existing = await db.scalar(
                select(SaleOrder).where(
                    SaleOrder.merchant_id == merchant_id,
                    SaleOrder.client_id == body.client_id,
                )
            )
            if existing:
                return {"code": 0, "data": _order_data(existing, duplicate=True)}
        raise
    await db.refresh(order)
    await _auto_reconcile_after_payment(db, merchant.id, order)
    data = _order_data(order)
    # 集点回执（加法不改写）：本期累点/抵扣回传给收银小票与徽标刷新。
    # points 恒为最终余额：先抵扣后累点，earn 路径返回的 points 已含两者；
    # 仅抵扣未累点（实付不足 1 点）时回退 redemption 的余额。
    if loyalty_redemption or loyalty_earned:
        loyalty_payload: dict = {}
        if loyalty_earned:
            loyalty_payload["earned"] = loyalty_earned["earned"]
            loyalty_payload["points"] = loyalty_earned["points"]
        if loyalty_redemption:
            loyalty_payload["redeemed_points"] = loyalty_redemption["points_used"]
            loyalty_payload["points_discount"] = float(loyalty_redemption["discount"])
            if not loyalty_earned:
                loyalty_payload["points"] = loyalty_redemption["points_after"]
        data["loyalty"] = loyalty_payload
    return {"code": 0, "data": data}


# ---------------------------------------------------------------------------
# 订单列表 / 收款
# ---------------------------------------------------------------------------


@router.get("/orders", response_model=AnyResponse)
async def list_sale_orders(
    page: int = 1,
    limit: int = 20,
    status: str | None = None,
    start: date | None = None,
    end: date | None = None,
    customer_name: str | None = Query(default=None, max_length=50),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # QA2-13（B-206）：limit 语义与 catalog 域统一为「≤0 → 空列表」。
    # 此前负 limit 直通 SQL，SQLite 把 LIMIT -N 视作无上限返回全量，
    # 与 catalog 域 limit=0/负数（空列表或 422）语义相反。
    # P1-1：clamp 收口到 core/pagination，另补 page<1 归 1（防 PG 负 OFFSET）。
    safe_limit = sanitize_limit(limit)
    page = sanitize_page(page)
    if safe_limit <= 0:
        return {"code": 0, "data": [], "meta": paged_envelope([], page, 0, 0)}
    offset = (page - 1) * safe_limit
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    filters = [SaleOrder.merchant_id == merchant.id]
    if status:
        filters.append(SaleOrder.status == status)
    # 起止日期按 CST 业务日切 created_at（与日结/对账任务同口径）：
    # DB 时间列为 naive UTC，用 cst_day_bounds_utc 换算成 [日始, 次日始) UTC 窗口。
    if start:
        filters.append(SaleOrder.created_at >= cst_day_bounds_utc(start)[0])
    if end:
        filters.append(SaleOrder.created_at < cst_day_bounds_utc(end)[1])
    if customer_name:
        # contains 语义；%/_ 是 LIKE 通配符，先转义避免「王_」匹配到「王大」「王二」
        kw = customer_name.strip().replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        if kw:
            # BUG-27：显式指定 escape='\' —— PG 默认转义符即反斜杠（行为本就
            # 正确），SQLite 无默认转义符，\_/ \% 会被按字面匹配导致搜索失配。
            filters.append(SaleOrder.customer_name.like(f"%{kw}%", escape="\\"))
    orders = (
        (
            await db.execute(
                select(SaleOrder)
                .where(*filters)
                .order_by(SaleOrder.created_at.desc())
                .offset(offset)
                .limit(safe_limit)
            )
        )
        .scalars()
        .all()
    )
    # BUG-035：前端此前拿不到总数，limit=100 封顶时静默截断无提示。
    # 复用同一 filters 计数（不含 offset/limit），把 total 透出到 meta，
    # 前端据此渲染「共 N 笔 / 仅显示前 L 笔」避免对账盲区。
    total = (
        await db.execute(select(func.count()).select_from(SaleOrder).where(*filters))
    ).scalar_one()
    data = [
        {
            **_order_data(order),
            "created_at": order.created_at.isoformat() if order.created_at else None,
        }
        for order in orders
    ]
    return {
        "code": 0,
        "data": data,
        "meta": paged_envelope(data, page, safe_limit, total),
    }


@router.get("/orders/held", response_model=AnyResponse)
async def list_held_orders(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """List all currently held (parked) orders for this merchant."""
    orders = (
        (
            await db.execute(
                select(SaleOrder)
                .where(
                    SaleOrder.merchant_id == merchant.id,
                    SaleOrder.status == "held",
                )
                .order_by(SaleOrder.held_at.desc())
            )
        )
        .scalars()
        .all()
    )

    # N+1 修复：挂单条数一条 GROUP BY 聚合后内存分发（范本见 purchase.py 的
    # 批量 item count），替代循环内逐单 select(func.count(SaleOrderItem.id))。
    order_ids = [order.id for order in orders]
    item_counts: dict = {}
    if order_ids:
        count_rows = (
            await db.execute(
                select(SaleOrderItem.order_id, func.count(SaleOrderItem.id))
                .where(SaleOrderItem.order_id.in_(order_ids))
                .group_by(SaleOrderItem.order_id)
            )
        ).all()
        item_counts = {row[0]: int(row[1]) for row in count_rows}

    result = []
    for order in orders:
        result.append(
            {
                "order_id": str(order.id),
                "order_no": order.order_no,
                "item_count": item_counts.get(order.id, 0),
                "total_amount": float(order.total_amount),
                "customer_name": order.customer_name,
                "held_at": order.held_at.isoformat() if order.held_at else None,
            }
        )

    return {"code": 0, "data": result}


@router.get("/orders/{order_id}", response_model=AnyResponse)
async def get_sale_order(
    order_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Get a single order with its items and payments."""
    order = await db.scalar(
        select(SaleOrder).where(
            SaleOrder.id == order_id,
            SaleOrder.merchant_id == merchant.id,
        )
    )
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")

    items = (
        (await db.execute(select(SaleOrderItem).where(SaleOrderItem.order_id == order.id)))
        .scalars()
        .all()
    )
    payments = (
        (await db.execute(select(Payment).where(Payment.order_id == order.id))).scalars().all()
    )

    product_ids = {item.product_id for item in items if item.product_id is not None}
    product_map = await _resolve_product_map(db, product_ids)

    # V6 规格收银：订单行规格回显（退款明细/小票/自助单确认卡用）
    spec_ids = {item.specification_id for item in items if item.specification_id}
    spec_names: dict[uuid.UUID, str] = {}
    if spec_ids:
        spec_rows = (
            await db.execute(
                select(ProductSpecification.id, ProductSpecification.name).where(
                    ProductSpecification.id.in_(spec_ids)
                )
            )
        ).all()
        spec_names = {row[0]: row[1] for row in spec_rows}

    return {
        "code": 0,
        "data": {
            **_order_data(order),
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "held_at": order.held_at.isoformat() if order.held_at else None,
            "refunded_at": order.refunded_at.isoformat() if order.refunded_at else None,
            "refund_reason": order.refund_reason,
            "note": order.note,
            "items": [
                {
                    "item_id": str(item.id),
                    "product_id": item.product_id,
                    "product_name": _product_label(product_map, item.product_id),
                    # V6：成交规格（NULL=按 SKU 标准价）
                    "specification_id": (
                        str(item.specification_id) if item.specification_id else None
                    ),
                    "specification_name": (
                        spec_names.get(item.specification_id) if item.specification_id else None
                    ),
                    "quantity": float(item.quantity),
                    "refund_quantity": float(item.refund_quantity or 0),
                    "unit": item.unit,
                    "unit_price": float(item.unit_price) if item.unit_price else None,
                    "total_amount": float(item.total_amount) if item.total_amount else None,
                    "return_to_stock": item.return_to_stock,
                }
                for item in items
            ],
            "payments": [
                {
                    "payment_id": str(p.id),
                    "amount": float(p.amount),
                    "method": p.method,
                    "status": p.status,
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                }
                for p in payments
            ],
        },
    }


@router.post("/orders/{order_id}/pay", response_model=AnyResponse)
async def pay_sale_order(
    order_id: uuid.UUID,
    body: PaySaleOrderRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    await ensure_settlement_open(db, merchant.id, cst_today())
    order = await db.scalar(
        select(SaleOrder)
        .where(
            SaleOrder.id == order_id,
            SaleOrder.merchant_id == merchant.id,
        )
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status in {"cancelled", "refunded", "partial_refund", "held", "pending_confirm"}:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=(
                "顾客自助单请先在「自助单」里确认接单（确认后才扣库存并进入收款）"
                if order.status == "pending_confirm"
                else "当前订单状态不可收款"
            ),
        )

    if body.transaction_id:
        existing_payment = await db.scalar(
            select(Payment).where(
                Payment.merchant_id == merchant.id,
                Payment.transaction_id == body.transaction_id,
            )
        )
        if existing_payment:
            return {
                "code": 0,
                "data": {
                    "payment_id": str(existing_payment.id),
                    "order_id": str(order.id),
                    "paid_amount": float(order.paid_amount or 0),
                    "status": order.status,
                    "duplicate": True,
                },
            }

    remaining = (order.total_amount - (order.paid_amount or Decimal("0"))).quantize(Decimal("0.01"))
    if remaining <= 0:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="订单已付清",
        )

    # Combo payment: if body.payments is provided, use it; otherwise single method
    if body.payments:
        # credit 是开单时的记账方式，收款端点再收 credit 等于用赊账还赊账
        if any(p.method == "credit" for p in body.payments):
            raise HTTPException(status_code=400, detail="收款方式不支持 credit，赊账请在开单时录入")
        previous_status = order.status
        total_pay = sum(
            (Decimal(str(p.amount)) for p in body.payments), start=Decimal("0")
        ).quantize(Decimal("0.01"))
        if total_pay > Decimal(str(remaining)):
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail=f"组合支付总额超过待收金额 {remaining}",
            )
        created_payments = []
        for p in body.payments:
            p_amt = Decimal(str(p.amount)).quantize(Decimal("0.01"))
            if p_amt <= 0:
                continue
            pay = Payment(
                merchant_id=merchant.id,
                order_id=order.id,
                amount=p_amt,
                method=p.method,
                status="success",
                note=body.note,
            )
            db.add(pay)
            created_payments.append(pay)
        await db.flush()
        order.paid_amount = (order.paid_amount or Decimal("0")) + total_pay
        if order.paid_amount >= order.total_amount:
            order.status = "paid"
            order.paid_at = utc_now()
        else:
            order.status = "partial"

        # 组合收款对赊账/部分付款订单同步记应收回款（与单笔路径口径一致）
        if order.customer_name and previous_status in {"credit", "partial"} and created_payments:
            await record_customer_receivable(
                db,
                merchant_id=merchant.id,
                customer_name=order.customer_name,
                amount=total_pay,
                direction="repay",
                sale_order_id=order.id,
                note=body.note or f"订单 {order.order_no} 组合回款",
                idempotency_key=f"sale-repay:{created_payments[0].id}",
            )
        # BE-021：收款完成（paid）时同步累点（幂等，赊账/挂单/自助单收款闭环一致）
        loyalty_earned = None
        if order.status == "paid" and (order.customer_name or "").strip():
            loyalty_earned = await earn_points_for_paid_order(
                db, merchant.id, order.id, order.customer_name, order.paid_amount
            )
        await db.commit()
        await _auto_reconcile_after_payment(db, merchant.id, order)
        resp_data: dict = {
            "payment_id": str(created_payments[0].id) if created_payments else None,
            "order_id": str(order.id),
            "paid_amount": float(order.paid_amount),
            "remaining_amount": float(order.total_amount - order.paid_amount),
            "status": order.status,
            "payments": [
                {"payment_id": str(p.id), "amount": float(p.amount), "method": p.method}
                for p in created_payments
            ],
            "duplicate": False,
        }
        if loyalty_earned:
            resp_data["loyalty"] = {
                "earned": loyalty_earned["earned"],
                "points": loyalty_earned["points"],
            }
        return {"code": 0, "data": resp_data}

    # Single payment (original logic)
    # BUG-002：amount 仅单笔支付分支需要（组合支付由 payments 求和），
    # schema 的 model_validator 已保证本分支 amount 非 None。
    amount = Decimal(str(body.amount)).quantize(Decimal("0.01"))
    if amount > remaining:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail=f"支付金额超过待收金额 {remaining}",
        )

    previous_status = order.status
    payment = Payment(
        merchant_id=merchant.id,
        order_id=order.id,
        amount=amount,
        method=body.method,
        status="success",
        transaction_id=body.transaction_id,
        note=body.note,
    )
    db.add(payment)
    await db.flush()

    order.paid_amount = (order.paid_amount or Decimal("0")) + amount
    if order.paid_amount >= order.total_amount:
        order.status = "paid"
        order.paid_at = utc_now()
    else:
        order.status = "partial"

    if order.customer_name and previous_status in {"credit", "partial"}:
        await record_customer_receivable(
            db,
            merchant_id=merchant.id,
            customer_name=order.customer_name,
            amount=amount,
            direction="repay",
            sale_order_id=order.id,
            note=body.note or f"订单 {order.order_no} 回款",
            idempotency_key=f"sale-repay:{payment.id}",
        )

    # BE-021：收款完成（paid）时同步累点
    loyalty_earned = None
    if order.status == "paid" and (order.customer_name or "").strip():
        loyalty_earned = await earn_points_for_paid_order(
            db, merchant.id, order.id, order.customer_name, order.paid_amount
        )

    await db.commit()
    await _auto_reconcile_after_payment(db, merchant.id, order)
    single_resp: dict = {
        "payment_id": str(payment.id),
        "order_id": str(order.id),
        "paid_amount": float(order.paid_amount),
        "remaining_amount": float(order.total_amount - order.paid_amount),
        "status": order.status,
        "duplicate": False,
    }
    if loyalty_earned:
        single_resp["loyalty"] = {
            "earned": loyalty_earned["earned"],
            "points": loyalty_earned["points"],
        }
    return {"code": 0, "data": single_resp}


# ---------------------------------------------------------------------------
# 退款 / 退货（P0）
# ---------------------------------------------------------------------------


async def _refund_single_item(
    db: AsyncSession,
    order: SaleOrder,
    item: SaleOrderItem,
    refund_qty: Decimal,
    return_to_stock: bool,
    reason: str,
    merchant_id: uuid.UUID,
    product_name: str,
) -> tuple[dict, InventoryRecord]:
    """Refund one line item: reverse inventory, optionally restock batch, write audit.

    Returns (result_dict, inventory_record) —— 返回库存记录引用供整单退款的
    ±0.01 折扣残差对齐（LOW(c)）同步修正 total_amount。
    """
    product_id = _require_product_id(item, action="执行库存退款")
    unit_price = item.unit_price or Decimal("0")
    # Fix 2: 行退款额按订单实付比例（total/gross）摊折扣。按毛额（数量×单价）退款
    # 会让 refunded_amount 超过实收，日结/月报多冲、remaining_amount 可为负。
    gross_amount = order.total_amount + (order.discount_amount or Decimal("0"))
    payable_ratio = order.total_amount / gross_amount if gross_amount > 0 else Decimal("1")
    refund_amount = (refund_qty * unit_price * payable_ratio).quantize(Decimal("0.01"))

    # Record refunded quantity on the item
    item.refund_quantity = (item.refund_quantity or Decimal("0")) + refund_qty
    item.return_to_stock = return_to_stock

    # Reverse inventory: positive quantity = stock returned
    inv_record = InventoryRecord(
        merchant_id=merchant_id,
        product_id=product_id,
        sku_id=item.sku_id,
        quantity=refund_qty if return_to_stock else Decimal("0"),
        unit=item.unit,
        unit_price=unit_price,
        unit_cost=item.unit_cost,
        total_amount=refund_amount,
        event_type="refund",
        event_time=utc_now(),
        source="pos",
        notes=f"退款退货 订单 {order.order_no}: {reason}",
        # P1 修复：同一商品行多次退款会撞唯一约束（merchant_id+idempotency_key）。
        # item.refund_quantity 在本函数开头已更新为本次退款后的累计值，
        # 加入幂等键可区分多次退款（单调递增），同时保留同一退款重试的幂等保护。
        # V5-C1: 原键 f"refund:{uuid}:{uuid}:{qty}" 长 82+，超出 VARCHAR(64)
        # → PG 拒写 500；short_idem_key 压缩后仍按源串确定性同键。
        idempotency_key=short_idem_key("refund", order.id, item.id, item.refund_quantity),
        client_id=order.client_id,
        client_reference=order.order_no,
    )
    db.add(inv_record)

    # If returning to sellable stock, add back to batches
    if return_to_stock:
        await return_to_batches(
            db,
            merchant_id,
            product_id,
            refund_qty,
            sku_id=item.sku_id,
        )

    return {
        "item_id": str(item.id),
        "product_name": product_name,
        "original_qty": float(item.quantity),
        "refund_qty": float(refund_qty),
        "refund_amount": float(refund_amount),
        "returned_to_stock": return_to_stock,
    }, inv_record


@router.post("/orders/{order_id}/refund", response_model=AnyResponse)
async def refund_order(
    order_id: uuid.UUID,
    body: RefundOrderRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("order_refund")),
):
    """Refund an entire order or specific items. Generates reverse ledger entries."""
    await ensure_settlement_open(db, merchant.id, cst_today())
    order = await db.scalar(
        select(SaleOrder)
        .where(
            SaleOrder.id == order_id,
            SaleOrder.merchant_id == merchant.id,
        )
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status in {"cancelled", "refunded", "pending", "held", "pending_confirm"}:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"当前订单状态({order.status})不可退款",
        )

    # Fetch all items
    items = (
        (await db.execute(select(SaleOrderItem).where(SaleOrderItem.order_id == order.id)))
        .scalars()
        .all()
    )
    item_map = {item.id: item for item in items}

    product_ids = {item.product_id for item in items if item.product_id is not None}
    product_map = await _resolve_product_map(db, product_ids)

    results: list[dict] = []
    refund_records: list[InventoryRecord] = []
    total_refund = Decimal("0")

    if body.items:
        # Partial refund: 按 item_id 聚合重复行数量再校验可退数量（BE-021）
        aggregated_refund: dict[uuid.UUID, tuple[Decimal, bool]] = {}
        for req_item in body.items:
            qty = Decimal(str(req_item.quantity)).quantize(Decimal("0.01"))
            if req_item.item_id in aggregated_refund:
                prev_qty, prev_rts = aggregated_refund[req_item.item_id]
                aggregated_refund[req_item.item_id] = (
                    prev_qty + qty,
                    prev_rts or req_item.return_to_stock,
                )
            else:
                aggregated_refund[req_item.item_id] = (qty, req_item.return_to_stock)

        refund_plan = []
        for item_id, (refund_qty, return_to_stock) in aggregated_refund.items():
            item = item_map.get(item_id)
            if not item:
                raise HTTPException(status_code=404, detail=f"订单行项目 {item_id} 不存在")
            _require_product_id(item, action="执行库存退款")
            already_refunded = item.refund_quantity or Decimal("0")
            available = item.quantity - already_refunded
            if refund_qty > available:
                raise BizHTTPException(
                    status_code=400,
                    biz_code=ErrorCode.QUANTITY_INVALID,
                    detail=f"退款数量{refund_qty}超过可退数量{available}",
                )
            refund_plan.append((item, return_to_stock, refund_qty))

        for item, return_to_stock, refund_qty in refund_plan:
            result, inv_record = await _refund_single_item(
                db,
                order,
                item,
                refund_qty,
                return_to_stock,
                body.reason,
                merchant.id,
                _product_label(product_map, item.product_id),
            )
            results.append(result)
            refund_records.append(inv_record)
            total_refund += Decimal(str(result["refund_amount"])).quantize(Decimal("0.01"))

        # Determine new status: check if ALL items are fully refunded
        all_items_refunded = all(
            (item.refund_quantity or Decimal("0")) >= item.quantity for item in items
        )
        if all_items_refunded:
            order.status = "refunded"
        else:
            order.status = "partial_refund"
    else:
        # Full refund
        full_refund_plan = []
        for item in items:
            remaining = item.quantity - (item.refund_quantity or Decimal("0"))
            if remaining <= 0:
                continue
            _require_product_id(item, action="执行库存退款")
            full_refund_plan.append((item, remaining))

        for item, remaining in full_refund_plan:
            result, inv_record = await _refund_single_item(
                db,
                order,
                item,
                remaining,
                body.return_to_stock,
                body.reason,
                merchant.id,
                _product_label(product_map, item.product_id),
            )
            results.append(result)
            refund_records.append(inv_record)
            total_refund += Decimal(str(result["refund_amount"])).quantize(Decimal("0.01"))
        order.status = "refunded"

    # Fix 2: 多行按比例摊折扣的舍入残差（±0.01）在"全部退清"时以订单实付净额
    # 对齐，保证整单退 refunded_amount 恰等于 total_amount（remaining == 0），
    # 恒等于实际反向 Payment + 应收冲减合计。
    if order.status == "refunded" and results:
        refund_target = order.total_amount - (order.refunded_amount or Decimal("0"))
        residual = (refund_target - total_refund).quantize(Decimal("0.01"))
        if residual != 0:
            last_amount = Decimal(str(results[-1]["refund_amount"])) + residual
            results[-1]["refund_amount"] = float(last_amount.quantize(Decimal("0.01")))
            # LOW(c) 修复：残差对齐不能只改 results 与 Payment 分配——
            # 对应 InventoryRecord.total_amount 同步写入对齐值，保证
            # 库存明细合计 == refunded_amount（±0.01 明细一致性）。
            refund_records[-1].total_amount = last_amount.quantize(Decimal("0.01"))
            total_refund = (total_refund + residual).quantize(Decimal("0.01"))

    this_refund_amount = total_refund
    order.refunded_amount = (order.refunded_amount or Decimal("0")) + total_refund
    order.refund_reason = body.reason
    order.refunded_at = utc_now()

    # BE-021：按退款比例扣回该笔订单已累计的熟客集点（事务内同提交）
    if this_refund_amount > 0 and order.total_amount > 0:
        await reverse_points_for_refund(
            db,
            merchant.id,
            order.id,
            this_refund_amount,
            order.total_amount,
            is_full_refund=(order.status == "refunded"),
        )

    # Create reverse payment records
    refund_methods: dict[str, Decimal] = {}
    payments = (
        (
            await db.execute(
                select(Payment).where(
                    Payment.order_id == order.id,
                    Payment.status == "success",
                )
            )
        )
        .scalars()
        .all()
    )
    for p in payments:
        refund_methods[p.method] = refund_methods.get(p.method, Decimal("0")) + p.amount

    # Refund proportionally across original payment methods
    if refund_methods:
        # Fix 1 配套：先退真金渠道（cash/wechat/alipay/card），再冲赊账应收。
        # 赊账+部分回款的订单退款时，客户真实付过的钱必须优先退还，余额再
        # 冲减应收 —— 反序会"现金不退、应收被多冲成负数"。
        method_order = {"cash": 0, "wechat": 1, "alipay": 2, "card": 3, "credit": 4}
        ordered_methods = sorted(refund_methods.items(), key=lambda kv: method_order.get(kv[0], 9))
        for method, original_amt in ordered_methods:
            # Scale: refund same proportion from each method
            if total_refund <= 0:
                break
            amt = min(original_amt, total_refund)
            db.add(
                Payment(
                    merchant_id=merchant.id,
                    order_id=order.id,
                    amount=-amt,  # negative = refund
                    method=method,
                    status="refunded",
                    note=f"退款 订单 {order.order_no}: {body.reason}",
                )
            )
            # If refund is credit, reduce receivable (capped at balance to prevent negative AR)
            if method == "credit" and (order.customer_name or "").strip():
                balance = await get_customer_balance(db, merchant.id, order.customer_name or "")
                repay_amt = min(amt, max(balance, Decimal("0"))).quantize(Decimal("0.01"))
                if repay_amt > 0:
                    await record_customer_receivable(
                        db,
                        merchant_id=merchant.id,
                        customer_name=order.customer_name or "",
                        amount=repay_amt,
                        direction="repay",
                        sale_order_id=order.id,
                        note=f"退款 订单 {order.order_no}: {body.reason}",
                        # P1 修复：加入 order.refunded_amount（上方已更新为含本次退款的累计值），
                        # 区分同一订单同渠道的多次退款，保留重试幂等。
                        # V5-C1: 原键 f"sale-refund:{uuid}:{method}:{amt}" 在退款额
                        # ≥ 万元时超过 VARCHAR(64) → PG 500；short_idem_key 压缩。
                        idempotency_key=short_idem_key(
                            "sale-refund", order.id, method, order.refunded_amount
                        ),
                    )
            total_refund -= amt

    # BUG-09：部分支付（credit/partial）订单退款时，成功流水合计可能小于退款额
    # （差额 = 退掉的未回款赊账部分）。此前差额在 total_refund -= amt 后被静默
    # 丢弃 —— 不产生反向流水也不冲应收，而 order.refunded_amount 已按全额累计，
    # 日结四流恒等式（total_sales = payments + credit + refund）被打破。
    # 修复：差额补记 method="credit" 反向流水；未付部分退的是「债」，同步冲减
    # 应收 —— 冲减额以客户当前余额封顶（与 /operations/customers/repay 同口径，
    # 防止无应收记录的存量单把余额冲成负数）。
    if total_refund > 0:
        db.add(
            Payment(
                merchant_id=merchant.id,
                order_id=order.id,
                amount=-total_refund,  # negative = refund
                method="credit",
                status="refunded",
                note=f"退款(未支付部分) 订单 {order.order_no}: {body.reason}",
            )
        )
        balance = await get_customer_balance(db, merchant.id, order.customer_name or "")
        repay_amt = min(total_refund, max(balance, Decimal("0"))).quantize(Decimal("0.01"))
        if repay_amt > 0:
            await record_customer_receivable(
                db,
                merchant_id=merchant.id,
                customer_name=order.customer_name or "",
                amount=repay_amt,
                direction="repay",
                sale_order_id=order.id,
                note=f"退款冲减未付欠款 订单 {order.order_no}: {body.reason}",
                idempotency_key=short_idem_key(
                    "sale-refund-unpaid", order.id, order.refunded_amount
                ),
            )
        total_refund = Decimal("0")

    # Audit
    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="pos_refund",
            target_table="sale_orders",
            target_id=str(order.id),
            after_data={
                "refund_reason": body.reason,
                "refund_amount": float(order.refunded_amount),
                "new_status": order.status,
                "items": results,
            },
            reason=body.reason,
            operator="merchant",
        )
    )

    await db.commit()
    await db.refresh(order)

    return {
        "code": 0,
        "message": f"退款完成，共退{len(results)}项，合计¥{float(order.refunded_amount)}",
        "data": {
            "order_id": str(order.id),
            "order_no": order.order_no,
            "refunded_amount": float(order.refunded_amount),
            "remaining_amount": float(order.total_amount - (order.refunded_amount or 0)),
            "new_status": order.status,
            "items": results,
        },
    }


# ---------------------------------------------------------------------------
# 挂单 / 取单（P0）
# ---------------------------------------------------------------------------


@router.post("/orders/hold", response_model=AnyResponse)
async def hold_order(
    body: HoldOrderRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Hold (park) an order for later checkout. No payment or inventory deduction yet."""
    await ensure_settlement_open(db, merchant.id, cst_today())
    # X8（QA 2026-10-04）：rollback 会 expire ORM 实例（async 下再访问触发
    # MissingGreenlet），兜底回查统一用本地 merchant_id（QA-10/F-02 同款）。
    merchant_id = merchant.id
    # X8：幂等预检 —— 同 client_id 的挂单已存在时直接重放既有单，
    # 与 create_sale_order 的 client_id 幂等口径一致。
    existing = await _find_held_order_by_client_id(db, merchant_id, body.client_id)
    if existing:
        return _held_order_data(existing, duplicate=True)

    order = SaleOrder(
        merchant_id=merchant_id,
        order_no=_generate_order_no(),
        status="held",
        client_id=body.client_id,
        # B-F01（QA 2026-10-10）：挂单同 create_sale_order 净化口径
        customer_name=_sanitize_display_name(body.customer_name) or None,
        discount_amount=Decimal(str(body.discount_amount)).quantize(Decimal("0.01")),
        note=_sanitize_display_name(body.note) or None,
        held_at=utc_now(),
    )
    db.add(order)
    try:
        await db.flush()
    except IntegrityError:
        # X8（QA 2026-10-04）：重复/并发提交相同 client_id 时唯一约束
        # uq_sale_order_client_per_merchant 在 INSERT（flush）即触发，此前未
        # 捕获 → 500（本轮 28 次最高频）。回滚后重查该 client_id 的挂单：
        # 命中 → 幂等返回既有单；无挂单态占用（如已支付订单持有该 client_id）
        # → 409 状态冲突，不吞异常假成功。
        await db.rollback()
        existing = await _find_held_order_by_client_id(db, merchant_id, body.client_id)
        if existing:
            return _held_order_data(existing, duplicate=True)
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="同 client_id 已存在订单，不能重复挂单",
        ) from None

    product_ids = {item.product_id for item in body.items}
    product_map = await _resolve_product_map(db, product_ids)
    missing = product_ids - set(product_map)
    if missing:
        raise HTTPException(status_code=400, detail=f"商品不存在: {sorted(missing)}")

    supplied_sku_ids = {item.sku_id for item in body.items if item.sku_id}
    sku_map = await _resolve_sku_map(db, merchant.id, supplied_sku_ids)
    if supplied_sku_ids - set(sku_map):
        raise HTTPException(status_code=400, detail="SKU不存在、已停用或不属于当前商户")
    # V6 规格收银：挂单与开单同一套规格校验/计价口径，取单扣库存流水随行带回。
    supplied_spec_ids = {item.specification_id for item in body.items if item.specification_id}
    spec_map = await _resolve_spec_map(db, merchant.id, supplied_spec_ids)
    if supplied_spec_ids - set(spec_map):
        raise HTTPException(status_code=400, detail="规格不存在、已停用或不属于当前商户")

    gross_total = Decimal("0")
    for request_item in body.items:
        product = product_map[request_item.product_id]
        sku_id = request_item.sku_id
        sku = sku_map.get(sku_id) if sku_id else None
        if sku_id is None:
            sku_id = await resolve_sku_id(db, merchant.id, product_id=request_item.product_id)
            if sku_id:
                sku = await db.get(ProductSKU, sku_id)

        spec = (
            spec_map.get(request_item.specification_id) if request_item.specification_id else None
        )
        if spec is not None and (sku_id is None or spec.sku_id != sku_id):
            raise HTTPException(
                status_code=400,
                detail=f"{product.name}规格「{spec.name}」不属于所选商品，请刷新重选",
            )

        quantity = Decimal(str(request_item.quantity)).quantize(Decimal("0.01"))
        unit_price = _resolve_unit_price(request_item.unit_price, sku, product.name, spec)
        await _check_price_override_permission(
            db, merchant, request, request_item.unit_price, unit_price, sku, spec
        )
        line_total = (quantity * unit_price).quantize(Decimal("0.01"))

        order_item = SaleOrderItem(
            id=uuid.uuid4(),
            order_id=order.id,
            merchant_id=merchant.id,
            sku_id=sku_id,
            product_id=request_item.product_id,
            specification_id=spec.id if spec is not None else None,
            quantity=quantity,
            unit=request_item.unit,
            unit_price=unit_price,
            total_amount=line_total,
        )
        db.add(order_item)
        gross_total += line_total

    if order.discount_amount > gross_total:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="优惠金额不能大于商品总额",
        )
    order.total_amount = (gross_total - order.discount_amount).quantize(Decimal("0.01"))

    await db.commit()
    await db.refresh(order)

    return _held_order_data(order)


@router.post("/orders/{order_id}/resume", response_model=AnyResponse)
async def resume_held_order(
    order_id: uuid.UUID,
    request: Request,
    body: ResumeHeldOrderRequest = ResumeHeldOrderRequest(),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Resume a held order: deduct inventory, process payment, finalize.

    Body may contain:
      - payment_method: str (single payment)
      - payments: list[{method, amount}] (combined payment)
      - customer_name: str (for credit)
      - discount_amount: float (updated discount)
      - note: str
    """
    has_credit_req = (not body.payments and body.payment_method == "credit") or any(
        p.method == "credit" for p in (body.payments or [])
    )
    if has_credit_req:
        await _ensure_operator_permission(db, merchant, request, "credit_sale")
    await ensure_settlement_open(db, merchant.id, cst_today())
    order = await db.scalar(
        select(SaleOrder)
        .where(
            SaleOrder.id == order_id,
            SaleOrder.merchant_id == merchant.id,
        )
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status != "held":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"只能取回挂单状态的订单，当前状态: {order.status}",
        )

    # Fetch items
    items = (
        (await db.execute(select(SaleOrderItem).where(SaleOrderItem.order_id == order.id)))
        .scalars()
        .all()
    )
    if not items:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="挂单内无商品，请取消后重新开单",
        )

    # Optionally update discount
    if body.discount_amount is not None:
        new_discount = Decimal(str(body.discount_amount)).quantize(Decimal("0.01"))
        gross = order.total_amount + order.discount_amount  # reverse-engineer gross
        if new_discount > gross:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.AMOUNT_INVALID,
                detail="优惠金额不能大于商品总额",
            )
        order.discount_amount = new_discount
        order.total_amount = (gross - new_discount).quantize(Decimal("0.01"))

    if body.note is not None:
        # BUG-05：取单改备注/客户名与开单/挂单同口径净化（B-F01 全站净化链，
        # 防存储型 XSS/CSV 公式注入经取单入口绕过）。
        order.note = _sanitize_display_name(body.note) or None
    if body.customer_name is not None:
        order.customer_name = _sanitize_display_name(body.customer_name) or None

    # Validate all historical rows before consuming any batch, preventing partial deductions.
    product_ids_by_item = {item.id: _require_product_id(item, action="取回挂单") for item in items}
    product_map = await _resolve_product_map(db, set(product_ids_by_item.values()))
    for item in items:
        product_id = product_ids_by_item[item.id]
        product_name = _product_label(product_map, product_id)
        consumption = await consume_batches_fifo_costed(
            db,
            merchant.id,
            product_id,
            item.quantity,
            sku_id=item.sku_id,
            # QA2-02：取回挂单与开单消耗同口径——启用无主批次回退。
            fallback_to_unowned=True,
        )
        consumed = consumption["quantity"]
        if consumed < item.quantity:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.INSUFFICIENT_STOCK,
                detail=f"{product_name}库存不足，需要{item.quantity}{item.unit}，可售{consumed}{item.unit}",
            )
        item.unit_cost = (
            (consumption["total_cost"] / consumed).quantize(Decimal("0.01"))
            if consumed > 0 and consumption["missing_cost_quantity"] == 0
            else None
        )
        db.add(
            InventoryRecord(
                merchant_id=merchant.id,
                product_id=product_id,
                sku_id=item.sku_id,
                # V6：规格随挂单行透传进销售流水（NULL=标准价口径）
                specification_id=item.specification_id,
                quantity=-item.quantity,
                unit=item.unit,
                unit_cost=item.unit_cost,
                unit_price=item.unit_price,
                total_amount=item.total_amount,
                event_type="sale",
                event_time=utc_now(),
                source="pos",
                notes=f"订单 {order.order_no}（取回挂单）",
                # V5-C1: 同创建订单路径，压缩后 ≤64（原 78 字符超列宽）。
                idempotency_key=short_idem_key("sale", order.id, item.id),
                client_id=order.client_id,
                client_reference=order.order_no,
            )
        )

    # Apply payment
    payments_raw = body.payments
    payment_method = body.payment_method
    has_credit = payment_method == "credit" or any(
        p.method == "credit" for p in (payments_raw or [])
    )
    if has_credit and not (order.customer_name or "").strip():
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="赊账订单必须填写客户名称",
        )
    await _apply_payments(
        db,
        order,
        merchant.id,
        order.total_amount,
        payment_method=payment_method if not payments_raw else None,
        payments=payments_raw,
        customer_name=order.customer_name,
    )

    # 收款成功按实付累点（与 create_sale_order 同口径：赊账单不累，重试幂等）
    loyalty_earned = None
    if order.status == "paid" and (order.customer_name or "").strip():
        loyalty_earned = await earn_points_for_paid_order(
            db, merchant.id, order.id, order.customer_name, order.paid_amount
        )

    order.held_at = None  # clear hold timestamp

    await db.commit()
    await db.refresh(order)
    await _auto_reconcile_after_payment(db, merchant.id, order)

    data = _order_data(order)
    if loyalty_earned:
        # 集点回执（加法不改写）：取单收款路径同样回传累点
        data["loyalty"] = {"earned": loyalty_earned["earned"], "points": loyalty_earned["points"]}
    return {
        "code": 0,
        "message": "挂单已取回并完成收款",
        "data": data,
    }


@router.delete("/orders/{order_id}", response_model=AnyResponse)
async def cancel_held_order(
    order_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a held order (only held orders can be cancelled without refund)."""
    # N8 修复（QA 2026-10-03）：日结 close 窗口内不得改变业务状态——此前
    # 取消挂单没有接日结锁，close 后 DELETE 挂单仍 200 改写状态为 cancelled
    # （同一窗口 resume 却被 409 拦截，口径自相矛盾），还会把已关账日排除在
    # 快照之外的取消动作漏进账本。补与 hold/resume 同款守卫（共享
    # ensure_settlement_open，文案/判定完全一致），放在订单行锁之前——
    # 全库锁序 Merchant → SaleOrder → InventoryRecord → 批次，商户行锁必须
    # 最先获取（见 settlement_guard 模块头）。
    await ensure_settlement_open(db, merchant.id, cst_today())
    order = await db.scalar(
        select(SaleOrder)
        .where(
            SaleOrder.id == order_id,
            SaleOrder.merchant_id == merchant.id,
        )
        # LOW(a) 修复：与 resume 支付路径竞态——无锁时取消方可能基于过期快照
        # 把已被并发取单支付的单覆写为 cancelled。FOR UPDATE 行锁后重读状态，
        # 已离开 held 的订单在这里被拒绝。
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status != "held":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"只能取消挂单状态的订单，当前状态: {order.status}。已支付订单请使用退款功能。",
        )

    order.status = "cancelled"
    await db.commit()

    return {
        "code": 0,
        "message": "挂单已取消",
        "data": {"order_id": str(order.id), "status": "cancelled"},
    }


# ---------------------------------------------------------------------------
# 日结对账
# ---------------------------------------------------------------------------


async def _auto_reconcile_after_payment(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    order: SaleOrder,
) -> None:
    """Best-effort auto-reconciliation after payment creation.

    Checks if there are imported channel bills for the same date and channel,
    and triggers reconciliation if so. Failures are rolled back and logged —
    reconciliation is non-blocking for the payment flow.
    """
    try:
        payments = (
            (
                await db.execute(
                    select(Payment.method).where(
                        Payment.order_id == order.id,
                        Payment.status == "success",
                    )
                )
            )
            .scalars()
            .all()
        )

        # credit 无外部渠道账单，不需要建渠道对账任务。
        unique_channels = set(payments) - {"credit"}
        # V5-H1: 渠道对账任务日按 CST 业务日（原 local_now().date() 在 Docker UTC
        # 下 CST 0-8 点会建到前一 UTC 日的任务，与日结窗口错位）。
        today = cst_today()
        fee_rate = Decimal("0.006")

        for channel in unique_channels:
            try:
                task = await get_or_create_task(db, merchant_id, channel, today)
            except IntegrityError:
                # Fix 4: 并发下 get_or_create_task 的 SELECT-then-INSERT 会撞
                # uq_recon_per_day_channel —— 回滚后重查拿到对方事务已提交的任务。
                await db.rollback()
                task = await get_or_create_task(db, merchant_id, channel, today)
            import_count = await db.scalar(
                select(func.count(ChannelBillImport.id)).where(ChannelBillImport.task_id == task.id)
            )
            if import_count and import_count > 0:
                await reconcile_task(db, task, fee_rate=fee_rate)
        # Fix 4: 调用点都在主事务 commit 之后，这里只 flush 不 commit 的话，
        # get_db 关闭 session 时整体隐式回滚，自动对账恒空转 —— 必须显式提交。
        await db.commit()
    except Exception:
        await db.rollback()
        logger.warning(
            "auto reconcile after payment failed: merchant=%s order=%s",
            merchant_id,
            order.id,
            exc_info=True,
        )


async def _check_settlement_locked(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    action_date: date | None = None,
) -> None:
    """如果当天日结已关闭，禁止业务操作（section 4.10 日结锁定）。

    日界按 CST 业务日（Asia/Shanghai, UTC+8）判定——原 local_now().date() 依赖
    服务器本地时区：Docker UTC 部署下 CST 凌晨 0-8 点会被判成前一 UTC 日，
    误锁前一天已日结的日期导致新单一律 409（V5-H1）。cst_today() 与摊贩
    认知中的「今天」及小程序 cstToday 提交口径一致。

    P2-3：实现收敛到共享守卫 ``settlement_guard.ensure_settlement_open``
    （先锁 Merchant 行再查 closed，堵 check-then-act 竞态）。此处保留薄壳：
    - expense / operations 路由仍 ``from app.routers.pos import
      _check_settlement_locked`` 复用（不在本次修改文件清单内）；
    - 日界在 pos 模块内解析后再传参，test_settlement_lock 对
      ``pos.cst_today`` 的 monkeypatch 继续生效。
    """
    await ensure_settlement_open(db, merchant_id, action_date or cst_today())


async def _estimate_daily_cogs(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    day_start: datetime,
    day_end: datetime,
) -> Decimal:
    """Estimate COGS from sold quantity and recent average purchase cost.

    day_start/day_end 为 naive UTC 的 [start, end) 半开区间（cst_day_bounds_utc）。
    """
    inventory_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                InventoryRecord.quantity,
                InventoryRecord.unit_cost,
            ).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided.is_(False),
                InventoryRecord.event_type.in_(("sale", "refund")),
                InventoryRecord.event_time >= day_start,
                InventoryRecord.event_time < day_end,
            )
        )
    ).all()
    if not inventory_rows:
        return Decimal("0")

    exact_cogs = Decimal("0")
    unknown_quantities: dict[int, Decimal] = {}
    for product_id, quantity, unit_cost in inventory_rows:
        normalized_quantity = _decimal_value(quantity)
        if unit_cost is not None:
            exact_cogs -= normalized_quantity * _decimal_value(unit_cost)
        else:
            unknown_quantities[product_id] = (
                unknown_quantities.get(product_id, Decimal("0")) - normalized_quantity
            )
    if not unknown_quantities:
        return exact_cogs.quantize(Decimal("0.01"))

    # QA-15：兜底成本口径为采购量加权平均 sum(qty×unit_cost)/sum(qty)，
    # 口径见 services/cogs.py（weighted_avg_purchase_costs，与 reports/twin
    # 同源；兜底窗口随共享口径统一为「近 30 个 CST 业务日」，此前 pos 副本
    # 锚定结算日且带 < day_end 上界）。服务返回 float 均价，此处转 Decimal
    # 延续日结 Decimal 运算，量化点不变（最终仍 .quantize(Decimal("0.01"))，
    # 日结金额逐值不变——test_pos_money_flow / test_settlement_lock 锁定）。
    # FIFO unit_cost 优先的逐行 Decimal 循环保留 pos 本地实现，未换
    # cogs.estimate_cogs（float 累加与 round 量化位置不同，有 sub-cent 偏移风险）。
    avg_costs_raw = await weighted_avg_purchase_costs(db, merchant_id, unknown_quantities)
    average_costs = {pid: _decimal_value(cost) for pid, cost in avg_costs_raw.items()}
    fallback_cogs = sum(
        (
            quantity * average_costs.get(product_id, Decimal("0"))
            for product_id, quantity in unknown_quantities.items()
        ),
        Decimal("0"),
    )
    return (exact_cogs + fallback_cogs).quantize(Decimal("0.01"))


async def _settlement_numbers(
    db: AsyncSession, merchant_id: uuid.UUID, settle_date: date
) -> SettlementNumbers:
    # 日结窗口按本地日界（CST UTC+8）切——DB 时间列存 naive UTC，用
    # cst_day_bounds_utc 把 settle_date 的 [00:00, 24:00) 换算成 naive UTC
    # 半开区间比对，避免凌晨 0-8 点的订单被归入前一日报表，也避免 aware
    # 边界在 asyncpg（PG naive TIMESTAMP 列）上直接 TypeError（V2-C2 口径）。
    day_start, day_end = cst_day_bounds_utc(settle_date)
    order_filters = (
        SaleOrder.merchant_id == merchant_id,
        SaleOrder.created_at >= day_start,
        SaleOrder.created_at < day_end,
        SaleOrder.status.not_in(("cancelled", "held", "pending_confirm")),
    )
    total_sales_raw, order_count, legacy_credit_raw = (
        await db.execute(
            select(
                func.coalesce(func.sum(SaleOrder.total_amount), Decimal("0")),
                func.count(SaleOrder.id),
                # Fix 3: 存量赊账订单（credit Payment 行上线前创建）没有 credit
                # 流水，保留原口径 total - paid；新数据统一按 credit Payment 行
                # 净额统计（见下方 by_method 之后）。
                func.coalesce(
                    func.sum(
                        case(
                            (
                                SaleOrder.status.in_(("credit", "partial"))
                                & ~_has_credit_payment(),
                                SaleOrder.total_amount - SaleOrder.paid_amount,
                            ),
                            else_=Decimal("0"),
                        )
                    ),
                    Decimal("0"),
                ),
            ).where(*order_filters)
        )
    ).one()
    # 销售总额（gross）：当日创建订单的金额合计（不含 cancelled/held/
    # pending_confirm——顾客待确认自助单未收款未扣库存，不入日结）。
    # QA 口径统一（净额拍板）：日结 total_sales 对外一律为净销售额
    # = gross_sales - 当日退款合计，与 total_payments（净额）同口径，
    # 「销售」与「实收」不再打架；gross 只作中间量，不直接出参。
    gross_sales = _decimal_value(total_sales_raw)
    legacy_credit = _decimal_value(legacy_credit_raw)

    # V1-H2 修复：退款改按「当日退款流水」归集 —— status="refunded" 的 Payment
    # 行合计取负，窗口与 payments 一样按 Payment.created_at 当日切。原口径
    # SUM(SaleOrder.refunded_amount) 按订单创建日归集：跨日退款时订单日重算
    # diff=-100（refunded_amount 计入订单日、反向流水两头都不计），退款日又
    # 什么都不显示，四流恒等式 total_sales = payments + credit + refund 被打破。
    # 流水口径下退款计入退款日，恒等式对跨日退款成立。
    refund_flow_row = await db.execute(
        select(func.coalesce(func.sum(Payment.amount), Decimal("0"))).where(
            Payment.merchant_id == merchant_id,
            Payment.status == "refunded",
            Payment.created_at >= day_start,
            Payment.created_at < day_end,
        )
    )
    refund_amount = (-_decimal_value(refund_flow_row.scalar())).quantize(Decimal("0.01"))

    # QA2-05：语音/离线渠道纳入日结口径 —— 日报 revenue 按 InventoryRecord
    # 聚合（source=voice/offline 的 sale/refund 行都在内），日结此前只统计
    # SaleOrder/Payment，同一笔语音卖 6 元「日报 +6、日结 +0」，两屏再分裂。
    # 按台账流水来源补齐（撤销行 is_voided=True 不计，与日报口径一致）：
    #   - 渠道销售并入 gross_sales、渠道退款并入 refunds_total（净额+单列退款
    #     语义不变）；
    #   - 渠道净额按现金渠道并入 payments（语音/离线无支付方式流水，摊主口径
    #     即现金成交；赊账语音单的回款仍由 customer_repay 承接回款侧），
    #     保证 diff = total_sales − total_payments − credit_amount 恒等不破坏。
    channel_rows = await db.execute(
        select(
            InventoryRecord.event_type,
            func.coalesce(func.sum(InventoryRecord.total_amount), Decimal("0")),
        )
        .where(
            InventoryRecord.merchant_id == merchant_id,
            InventoryRecord.is_voided.is_(False),
            InventoryRecord.event_type.in_(("sale", "refund")),
            InventoryRecord.source.in_(("voice", "offline")),
            InventoryRecord.event_time >= day_start,
            InventoryRecord.event_time < day_end,
        )
        .group_by(InventoryRecord.event_type)
    )
    channel_amounts = {
        event_type: _decimal_value(amount) for event_type, amount in channel_rows.all()
    }
    channel_sales = channel_amounts.get("sale", Decimal("0"))
    channel_refunds = channel_amounts.get("refund", Decimal("0"))
    gross_sales = (gross_sales + channel_sales).quantize(Decimal("0.01"))

    # RA-04：渠道赊账销售不计现金 —— 语音赊账单 confirm 时按
    # voice:{log.id}:charge 幂等键落 CustomerReceivable（无 SaleOrder），
    # 据此以幂等键结构化识别渠道赊账净额，从渠道现金净额中剥到
    # credit_amount（赊账未收现款，回款由 customer_repay 承接）。撤销/修改
    # 的差额冲销行（voice_ledger 按 :void:/edit 序号键生成）同步从净额中
    # 扣除，保证撤销后 credit_amount 归零、diff = total_sales − payments
    # − credit_amount 恒等不破坏。POS 赊账（sale-credit:* 键、有 Payment
    # 行）不命中 voice: 前缀，口径不受影响。
    from app.models.accounts import CustomerReceivable

    channel_credit_charge_row = await db.execute(
        select(func.coalesce(func.sum(CustomerReceivable.amount), Decimal("0"))).where(
            CustomerReceivable.merchant_id == merchant_id,
            CustomerReceivable.direction == "charge",
            CustomerReceivable.created_at >= day_start,
            CustomerReceivable.created_at < day_end,
            CustomerReceivable.idempotency_key.like("voice:%:charge"),
            CustomerReceivable.idempotency_key.notlike("%:void:charge"),
            CustomerReceivable.idempotency_key.notlike("%:edit%:charge"),
        )
    )
    channel_credit_reversal_row = await db.execute(
        select(func.coalesce(func.sum(CustomerReceivable.amount), Decimal("0"))).where(
            CustomerReceivable.merchant_id == merchant_id,
            CustomerReceivable.direction == "repay",
            CustomerReceivable.created_at >= day_start,
            CustomerReceivable.created_at < day_end,
            or_(
                CustomerReceivable.idempotency_key.like("%:void:repay"),
                CustomerReceivable.idempotency_key.like("%:edit%:repay"),
            ),
        )
    )
    channel_credit = (
        _decimal_value(channel_credit_charge_row.scalar())
        - _decimal_value(channel_credit_reversal_row.scalar())
    ).quantize(Decimal("0.01"))
    channel_cash = (channel_sales - channel_refunds - channel_credit).quantize(Decimal("0.01"))

    # 退款合计（正数）单列保留信息量：refunds_total 与 total_sales(净) 一起看，
    # 净销售额 + 退款合计 = 销售总额，摊主想看毛额时可自行还原。
    # QA2-05：含语音/离线渠道的当日退款行（此前只统计 POS 反向 Payment）。
    refunds_total = (refund_amount + channel_refunds).quantize(Decimal("0.01"))
    # 净销售额 = 销售总额 - 当日退款（跨日退款计退款日，可为负，与 payments 同口径）
    total_sales = (gross_sales - refunds_total).quantize(Decimal("0.01"))

    payment_rows = (
        await db.execute(
            select(Payment.method, func.coalesce(func.sum(Payment.amount), Decimal("0")))
            .join(SaleOrder, SaleOrder.id == Payment.order_id)
            .where(
                Payment.merchant_id == merchant_id,
                Payment.status.in_(("success", "refunded")),
                Payment.created_at >= day_start,
                Payment.created_at < day_end,
                # V1-H2 配套：退款流水按退款日落账（不要求订单当日创建，跨日退款
                # 的反向流水计入退款日的渠道额/payments）；正向收款仍要求订单当日
                # 创建 —— 跨日回款的正向流水不进 payments（由 customer_repay 承接，
                # 否则回款日 payments 与 customer_repay 双算）。
                or_(
                    Payment.status == "refunded",
                    and_(
                        SaleOrder.created_at >= day_start,
                        SaleOrder.created_at < day_end,
                        SaleOrder.status.not_in(("cancelled", "held", "pending_confirm")),
                    ),
                ),
            )
            .group_by(Payment.method)
        )
    ).all()
    by_method: dict[str, Decimal] = {
        method: _decimal_value(amount) for method, amount in payment_rows
    }
    cash = by_method.get("cash", Decimal("0"))
    wechat = by_method.get("wechat", Decimal("0"))
    alipay = by_method.get("alipay", Decimal("0"))
    card = by_method.get("card", Decimal("0"))
    # QA2-05：语音/离线渠道净额按现金渠道并入（口径见上方渠道流水查询处），
    # diff = total_sales − total_payments − credit_amount 恒等保持归零。
    cash = (cash + channel_cash).quantize(Decimal("0.01"))
    payments = cash + wechat + alipay + card

    # 采购付款（当日 supplier payments）
    # F4: 排除退货抵扣（note 以"退货抵扣"开头）——这些是虚拟流水，把退货
    # 当作冲减应付处理，商户并未实际付出现金，不应计入 net_cash_flow。
    from app.models.accounts import SupplierPayable

    purchase_paid_row = await db.execute(
        select(func.coalesce(func.sum(SupplierPayable.amount), Decimal("0"))).where(
            SupplierPayable.merchant_id == merchant_id,
            SupplierPayable.direction == "payment",
            SupplierPayable.created_at >= day_start,
            SupplierPayable.created_at < day_end,
            SupplierPayable.note.notlike("退货抵扣%"),
        )
    )
    purchase_paid = _decimal_value(purchase_paid_row.scalar())

    # 新增供应商欠款（当日产生的应付）
    purchase_new_debt_row = await db.execute(
        select(func.coalesce(func.sum(SupplierPayable.amount), Decimal("0"))).where(
            SupplierPayable.merchant_id == merchant_id,
            SupplierPayable.direction == "purchase",
            SupplierPayable.created_at >= day_start,
            SupplierPayable.created_at < day_end,
        )
    )
    purchase_new_debt = _decimal_value(purchase_new_debt_row.scalar())

    # 客户回款
    # F4: 排除退款对冲（note 以"退款"开头）——退款时赊账反向冲减应收，
    # 但客户并未实际回款现金，不应计入 net_cash_flow。
    from app.models.accounts import CustomerReceivable

    customer_repay_row = await db.execute(
        select(func.coalesce(func.sum(CustomerReceivable.amount), Decimal("0"))).where(
            CustomerReceivable.merchant_id == merchant_id,
            CustomerReceivable.direction == "repay",
            CustomerReceivable.created_at >= day_start,
            CustomerReceivable.created_at < day_end,
            CustomerReceivable.note.notlike("退款%"),
            # RA-05：语音赊账链的冲销/冲正差额行（voice_ledger.
            # sync_voice_receivables 按 :void:/edit 序号幂等键生成）是账务
            # 对冲、不是真实现金回款，按幂等键结构化排除 —— 此前仅按
            # note like '退款%' 排除，「语音冲销 voice:…」不命中，void 后
            # customer_repay 残留、net_cash_flow 幻影。真实回款键
            # （voice:{log.id}:repay / customer-repay:* / sale-repay:*）
            # 不含 :void:/edit 序号段，不受影响；NULL 键历史行按原口径保留。
            or_(
                CustomerReceivable.idempotency_key.is_(None),
                and_(
                    CustomerReceivable.idempotency_key.notlike("%:void:repay"),
                    CustomerReceivable.idempotency_key.notlike("%:edit%:repay"),
                ),
            ),
        )
    )
    customer_repay = _decimal_value(customer_repay_row.scalar())

    # V1-H3 修复：net_cash_flow 的 customer_repay 须排除「订单当日创建且其真金
    # Payment 已计入 payments」的回款行 —— 当日赊账当日回款时 payments 已含该笔
    # 回款，再计一次 customer_repay 会双算（净流 8 vs 物理 4）。排除量按
    # credit_repay_row 同套 join 口径计算（订单当日创建 + 窗口内 repay 行），
    # 但不要求订单存在 credit 流水：当日创建订单的回款 Payment 必然已进
    # payments（payments 只按订单当日创建过滤），与是否落过 credit 行无关。
    same_day_order_repay_row = await db.execute(
        select(func.coalesce(func.sum(CustomerReceivable.amount), Decimal("0")))
        .join(SaleOrder, SaleOrder.id == CustomerReceivable.sale_order_id)
        .where(
            CustomerReceivable.merchant_id == merchant_id,
            CustomerReceivable.direction == "repay",
            CustomerReceivable.note.notlike("退款%"),
            CustomerReceivable.created_at >= day_start,
            CustomerReceivable.created_at < day_end,
            SaleOrder.merchant_id == merchant_id,
            SaleOrder.created_at >= day_start,
            SaleOrder.created_at < day_end,
            SaleOrder.status.not_in(("cancelled", "held", "pending_confirm")),
        )
    )
    same_day_order_repay = _decimal_value(same_day_order_repay_row.scalar())
    customer_repay = (customer_repay - same_day_order_repay).quantize(Decimal("0.01"))

    # Fix 3: 赊账金额主口径 = 窗口内订单的 credit Payment 行净额（success 正向
    # 行 + refunded 反向行）。组合支付含 credit 的订单（status="paid"）由此纳入，
    # 净额恒等式 total_sales(净) = payments + credit_amount 对其恒成立；纯赊账
    # 订单（status="credit"）同样成立。当日真实回款已计入 payments，须从
    # credit_amount 中扣除避免双算；存量无流水订单走 legacy_credit 原口径。
    credit_repay_row = await db.execute(
        select(func.coalesce(func.sum(CustomerReceivable.amount), Decimal("0")))
        .join(SaleOrder, SaleOrder.id == CustomerReceivable.sale_order_id)
        .where(
            CustomerReceivable.merchant_id == merchant_id,
            CustomerReceivable.direction == "repay",
            CustomerReceivable.note.notlike("退款%"),
            CustomerReceivable.created_at >= day_start,
            CustomerReceivable.created_at < day_end,
            SaleOrder.merchant_id == merchant_id,
            SaleOrder.created_at >= day_start,
            SaleOrder.created_at < day_end,
            SaleOrder.status.not_in(("cancelled", "held", "pending_confirm")),
            _has_credit_payment(),
        )
    )
    credit_amount = (
        by_method.get("credit", Decimal("0"))
        + legacy_credit
        + channel_credit  # RA-04：渠道赊账净额（语音赊账单），与现金渠道互斥
        - _decimal_value(credit_repay_row.scalar())
    ).quantize(Decimal("0.01"))

    # 报损成本
    waste_cost_row = await db.execute(
        select(func.coalesce(func.sum(InventoryRecord.total_amount), Decimal("0"))).where(
            InventoryRecord.merchant_id == merchant_id,
            InventoryRecord.event_type == "waste",
            # RA-09：撤销的报损行不计 waste_cost（与上方 channel_rows 及日报
            # waste_amount 口径一致）——此前 void 后日结 waste_cost 不回落，
            # 与日报两屏打架，closed 日快照也被污染。
            InventoryRecord.is_voided.is_(False),
            InventoryRecord.event_time >= day_start,
            InventoryRecord.event_time < day_end,
        )
    )
    waste_cost = abs(_decimal_value(waste_cost_row.scalar()))

    # 自助单占比（source=customer）：日报/日结按来源维度分摊——顾客扫码下单、
    # 摊主确认收款的单子统计当日单量与销售额（口径与上方 order_filters 一致，
    # 仅再限定 source=customer）。
    customer_source_row = await db.execute(
        select(
            func.count(SaleOrder.id),
            func.coalesce(func.sum(SaleOrder.total_amount), Decimal("0")),
        ).where(
            SaleOrder.merchant_id == merchant_id,
            SaleOrder.source == "customer",
            SaleOrder.created_at >= day_start,
            SaleOrder.created_at < day_end,
            SaleOrder.status.not_in(("cancelled", "held", "pending_confirm")),
        )
    )
    customer_source = customer_source_row.one()
    customer_order_count = int(customer_source[0] or 0)
    customer_sales = _decimal_value(customer_source[1]).quantize(Decimal("0.01"))

    estimated_cogs = await _estimate_daily_cogs(db, merchant_id, day_start, day_end)
    net_cash_flow = payments + customer_repay - purchase_paid
    # 毛利 = 净销售额 - 已售成本（total_sales 已扣退款，不再重复减 refund）
    estimated_gross_profit = total_sales - estimated_cogs

    return {
        "total_sales": total_sales,
        "order_count": int(order_count),
        # 自助单分摊（source=customer）：单量 + 销售额，摊主看高峰免录入占比
        "customer_order_count": customer_order_count,
        "customer_sales": customer_sales,
        "refunds_total": refunds_total,
        "total_payments": payments,
        "cash_amount": cash,
        "wechat_amount": wechat,
        "alipay_amount": alipay,
        "card_amount": card,
        "credit_amount": credit_amount,
        "refund_amount": refund_amount,
        "purchase_paid": purchase_paid,
        "purchase_new_debt": purchase_new_debt,
        "customer_repay": customer_repay,
        "waste_cost": waste_cost,
        "net_cash_flow": net_cash_flow,
        "estimated_cogs": estimated_cogs,
        "estimated_gross_profit": estimated_gross_profit,
        # 净额口径 diff：净销售额 - 净实收 - 赊账净额。total_sales 已含退款冲减
        # （退款流水同时为负计入 payments/credit），跨日/当日退款均自洽归零；
        # 非 0 仅在真有账目差异（漏记流水/手工改账）时出现。
        "diff_amount": total_sales - payments - credit_amount,
    }


@router.post("/daily-settlement/{settle_date}/close", response_model=AnyResponse)
async def close_daily_settlement(
    settle_date: date,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("daily_settle")),
):
    # V5-H1: 未来日期守卫同样按 CST 业务日判定（Docker UTC 下 CST 0-8 点时
    # local_now().date() 会把 CST 今天误判成未来日期，拒绝正当日结）。
    if settle_date > cst_today():
        raise HTTPException(status_code=400, detail="不可关闭未来日期的日结")
    # P2-3：先锁商户行再算快照 —— 与业务写入守卫（ensure_settlement_open）
    # 抢同一把每商户串行化锁。此前快照计算与 close 提交全程无锁，并发业务
    # 流水可以在「快照算完 → 提交之前」入账，日结快照漏记该笔（TOCTOU）。
    # 必须在快照计算之前加锁：拿到锁之后才开始算，等价于让并发的业务写入
    # 要么先于快照提交（被计入）、要么后于 close 提交（被 409 拦截）。
    # 锁序：Merchant 在 VoiceLog / InventoryRecord / 批次等一切行锁之前
    # （settlement_guard 模块头注释的锁序约束）。
    await lock_merchant_row(db, merchant.id)
    merchant_id = merchant.id  # 快照：rollback 会过期 ORM 对象，后续一律用本地值
    numbers = await _settlement_numbers(db, merchant_id, settle_date)
    settlement = await db.scalar(
        select(DailySettlement).where(
            DailySettlement.merchant_id == merchant_id,
            DailySettlement.date == settle_date,
        )
    )
    if settlement and settlement.status == "closed":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.SETTLEMENT_LOCKED,
            detail="该日结已关闭，不可重复关闭",
        )
    # P2-3 第二层兜底：并发双发 close 的最后防线。第一层是上方的商户行锁
    # （lock_merchant_row）——PG 上它把两个请求串行化，后来者必走上面
    # 「已关闭 → 409」；但 SQLite（dev 库/单测）静默忽略 FOR UPDATE，两个请求
    # 可能双双通过检查，落 settlement 行时撞 UNIQUE(merchant_id, date)——实测
    # 异常点是下方 Reconciliation 查询触发的 autoflush，表现为 500。这里把
    # upsert 显式提前 flush 到受控点：IntegrityError → rollback → 重查该日，
    # 对方已 closed 则抛与上面同文案同 biz_code(40901) 的 409（并发双发
    # [200, 409]，永不 500）；对方行是 open（close/reopen 竞态）或已回滚
    # （无行）则基于最新状态重试一次。
    for _attempt in (0, 1):
        if settlement is None:
            settlement = DailySettlement(merchant_id=merchant_id, date=settle_date)
            db.add(settlement)
        for field in (
            "total_sales",
            "total_payments",
            "cash_amount",
            "wechat_amount",
            "alipay_amount",
            "card_amount",
            "credit_amount",
            "diff_amount",
        ):
            setattr(settlement, field, numbers.get(field, Decimal("0")))
        # P2-6：完整统计快照落库（order_count/refund_amount/estimated_cogs 等），
        # closed 回显不再依赖列集合（此前 order_count 回显为 None）。
        settlement.snapshot = {
            k: float(v) if isinstance(v, Decimal) else v for k, v in numbers.items()
        }
        settlement.status = "closed"
        settlement.closed_at = utc_now()
        try:
            await db.flush()
            break
        except IntegrityError:
            await db.rollback()
            settlement = await db.scalar(
                select(DailySettlement).where(
                    DailySettlement.merchant_id == merchant_id,
                    DailySettlement.date == settle_date,
                )
            )
            if settlement is not None and settlement.status == "closed":
                raise BizHTTPException(
                    status_code=409,
                    biz_code=ErrorCode.SETTLEMENT_LOCKED,
                    detail="该日结已关闭，不可重复关闭",
                ) from None
            # settlement 为 None（冲突方已回滚）或 open（close/reopen 竞态）：
            # 下一轮基于最新状态重试——None 重建行、open 直接 UPDATE 该行。
            # 重试的 upsert 若仍冲突，由 commit 段兜底（见下）。
    else:
        # 两次 flush 均失败且重查无行：防御路径（正常并发下不可达），按同一
        # 文案 409，绝不让并发双发演成 500。
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.SETTLEMENT_LOCKED,
            detail="该日结已关闭，不可重复关闭",
        )

    reconciliation = await db.scalar(
        select(Reconciliation).where(
            Reconciliation.merchant_id == merchant_id,
            Reconciliation.date == settle_date,
        )
    )
    if reconciliation is None:
        reconciliation = Reconciliation(merchant_id=merchant_id, date=settle_date)
        db.add(reconciliation)
    # 净额口径：sale_total(净销售) 与 payment_total(净实收) 同口径，正常记账时
    # diff_amount==0 → 对账状态 balanced；非 0 即真差异。
    reconciliation.sale_total = numbers["total_sales"]
    reconciliation.payment_total = numbers["total_payments"]
    reconciliation.diff_amount = numbers["diff_amount"]
    reconciliation.status = "balanced" if numbers["diff_amount"] == 0 else "exception"

    db.add(
        AuditLog(
            merchant_id=merchant_id,
            action="daily_settlement_close",
            target_table="daily_settlements",
            target_id=str(settlement.id),
            after_data={k: float(v) if isinstance(v, Decimal) else v for k, v in numbers.items()},
            reason=f"日结 {settle_date}",
            operator="merchant",
        )
    )

    try:
        await db.commit()
    except IntegrityError:
        # commit 段兜底（与受控 flush 同语义）：极端时序下提交才暴露唯一约束
        # 冲突 → 回滚重查，对方已 close 则按同一文案抛 409；否则原样上抛
        # （真实基础设施错误，不属于并发双发场景，不吞成误导性文案）。
        await db.rollback()
        winner = await db.scalar(
            select(DailySettlement).where(
                DailySettlement.merchant_id == merchant_id,
                DailySettlement.date == settle_date,
            )
        )
        if winner is not None and winner.status == "closed":
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.SETTLEMENT_LOCKED,
                detail="该日结已关闭，不可重复关闭",
            ) from None
        raise
    return {
        "code": 0,
        "data": {
            "date": settle_date.isoformat(),
            **{
                key: float(value) if isinstance(value, Decimal) else value
                for key, value in numbers.items()
            },
            "status": settlement.status,
        },
    }


@router.post("/daily-settlement/{settle_date}/reopen", response_model=AnyResponse)
async def reopen_daily_settlement(
    settle_date: date,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("daily_settle")),
):
    """重开当日日结（P1-3 闭环配套）：closed → open，解除业务录入锁定。

    场景：摊主傍晚日结后晚上又卖了单 → 语音/POS 被「日结已关闭」拦截。
    点「重新日结」先走本端点重开，补录账目后再正式 close（快照重算覆盖）。
    幂等：本就是 open 时直接返回成功。
    """
    if settle_date > cst_today():
        raise HTTPException(status_code=400, detail="不可重开未来日期的日结")
    settlement = await db.scalar(
        select(DailySettlement).where(
            DailySettlement.merchant_id == merchant.id,
            DailySettlement.date == settle_date,
        )
    )
    if settlement is None:
        raise HTTPException(status_code=404, detail="该日尚未日结，无需重开")
    if settlement.status == "closed":
        settlement.status = "open"
        settlement.closed_at = None
        settlement.snapshot = None
        db.add(
            AuditLog(
                merchant_id=merchant.id,
                action="daily_settlement_reopen",
                target_table="daily_settlements",
                target_id=str(settlement.id),
                reason=f"重开日结 {settle_date}（补录后需重新日结）",
                operator="merchant",
            )
        )
        await db.commit()
    return {
        "code": 0,
        "message": f"日结已重开（{settle_date}），补录完成后请重新日结",
        "data": {"date": settle_date.isoformat(), "status": "open"},
    }


async def day_settlement_total_sales(
    db: AsyncSession, merchant_id: uuid.UUID, day: date
) -> Decimal:
    """当日日结 ``total_sales`` —— percent 分账的物化基数（F1 口径修正）。

    - closed：取关闭时快照（``snapshot.total_sales``，旧行无快照回退列值），
      分账比例锚定日结单口径，不随后续流水漂移；
    - open / 无日结行：实时计算（``_settlement_numbers``，与日结详情 GET 的
      live 路径同源，POS 侧复用既有实现）。
    """
    settlement = await db.scalar(
        select(DailySettlement).where(
            DailySettlement.merchant_id == merchant_id,
            DailySettlement.date == day,
        )
    )
    if settlement is not None and settlement.status == "closed":
        if settlement.snapshot and settlement.snapshot.get("total_sales") is not None:
            return _decimal_value(settlement.snapshot["total_sales"]).quantize(Decimal("0.01"))
        return _decimal_value(settlement.total_sales)
    numbers = await _settlement_numbers(db, merchant_id, day)
    return numbers["total_sales"]


class HelperSharesBreakdown(TypedDict):
    """帮工分账按 basis 分桶的聚合结果（F1 口径修正）。"""

    fixed_total: Decimal
    percent_items: list[dict]
    percent_amount: Decimal
    helper_shares_total: Decimal
    count: int


async def helper_shares_breakdown(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    rows: Sequence[HelperShare],
    day_total_sales: Decimal | None = None,
) -> HelperSharesBreakdown:
    """帮工分账按 basis 分桶聚合（F1 口径修正，shares / pos / expense 共用）。

    fixed（元）与 percent（百分数）量纲不同，合计不得混加（原实现
    ``SUM(amount)`` 把 10 元固定额与 10% 比例直接相加，口径错误）：
      - ``fixed_total``   = Σ fixed.amount（元）；
      - ``percent_items`` = 逐条物化 percent 分账：
        ``amount = 当日日结 total_sales × percent / 100``（基数取法见
        ``day_settlement_total_sales``：closed 取关闭快照、open 实时计算；
        逐条 quantize 0.01 —— 与逐人发钱口径对齐，多人同日比例各自物化后求和）；
      - ``percent_amount``      = Σ percent_items.amount；
      - ``helper_shares_total`` = fixed_total + percent_amount（记录型合计）。

    ``day_total_sales`` 为调用方已算好的当日基数（可选，避免重复实时计算；
    多日窗口时本函数按 share_date 逐日自查/缓存）。
    """
    fixed_total = sum((r.amount for r in rows if r.basis != "percent"), Decimal("0"))
    percent_rows = [r for r in rows if r.basis == "percent"]
    percent_items: list[dict] = []
    percent_amount = Decimal("0")
    if percent_rows:
        day_sales_cache: dict[date, Decimal] = {}
        if day_total_sales is not None:
            # 调用方已算好的当日基数（单日聚合场景，如日结详情 open 路径复用
            # 同一次 _settlement_numbers）：直接作首日缓存，避免重复实时计算。
            day_sales_cache[percent_rows[0].share_date] = day_total_sales
        for r in percent_rows:
            base = day_sales_cache.get(r.share_date)
            if base is None:
                base = await day_settlement_total_sales(db, merchant_id, r.share_date)
                day_sales_cache[r.share_date] = base
            amount = (base * r.amount / Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            percent_amount += amount
            percent_items.append(
                {
                    "id": str(r.id),
                    "staff_name": r.staff_name,
                    "share_date": r.share_date.isoformat(),
                    "percent": float(r.amount),
                    "base_sales": float(base),
                    "amount": float(amount),
                }
            )
    return HelperSharesBreakdown(
        fixed_total=fixed_total.quantize(Decimal("0.01")),
        percent_items=percent_items,
        percent_amount=percent_amount.quantize(Decimal("0.01")),
        helper_shares_total=(fixed_total + percent_amount).quantize(Decimal("0.01")),
        count=len(rows),
    )


def _helper_shares_response_fields(shares: HelperSharesBreakdown) -> dict:
    """分账分桶字段 → 响应片段（追加式，只读，不参与日结金额口径）。"""
    return {
        "helper_shares_total": float(shares["helper_shares_total"]),
        "helper_shares_count": shares["count"],
        "fixed_total": float(shares["fixed_total"]),
        "percent_items": shares["percent_items"],
        "percent_amount": float(shares["percent_amount"]),
    }


async def _helper_shares_summary(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    day: date,
    day_total_sales: Decimal | None = None,
) -> HelperSharesBreakdown:
    """帮工日结分账（记录型）当日合计 — 只读聚合，不参与日结金额计算。

    口径（防双计）：helper_shares 是纯记账/对账数据，不产生费用或资金流水，
    不写 expenses（人工成本已由 Expense.category="labor" 覆盖），也不进入
    _settlement_numbers / close 的任何金额字段；仅作为日结详情 GET 的附加
    只读字段（helper_shares_total / helper_shares_count 及 F1 分桶字段）回显
    供摊主对账。聚合按 basis 分桶（见 helper_shares_breakdown）。
    """
    rows = (
        (
            await db.execute(
                select(HelperShare).where(
                    HelperShare.merchant_id == merchant_id,
                    HelperShare.share_date == day,
                )
            )
        )
        .scalars()
        .all()
    )
    return await helper_shares_breakdown(db, merchant_id, rows, day_total_sales)


@router.get("/daily-settlement/{settle_date}", response_model=AnyResponse)
async def get_daily_settlement(
    settle_date: date,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BUG-07：响应含 estimated_cogs / estimated_gross_profit 成本与毛利，
    # 与 reports/expense 同口径挂 view_profit，防 cashier 越权读利润。
    _perm=Depends(require_permission("view_profit")),
):
    # 附加只读合计（open/closed 两条路径都回显；无记录则 0，不改动既有字段）：
    # 帮工分账为记录型对账数据，不参与日结金额/diff 计算。
    settlement = await db.scalar(
        select(DailySettlement).where(
            DailySettlement.merchant_id == merchant.id,
            DailySettlement.date == settle_date,
        )
    )
    # QA-18：open（含 reopen 后补录中）一律走 live 实时计算，与行不存在路径
    # 同源——此前对已存在行一律回读关闭时的列值/快照，reopen 后新流水不体现、
    # refunds_total 丢失，status=open 却显示陈旧数字误导实时账。
    if not settlement or settlement.status != "closed":
        # Return live numbers if not yet closed
        numbers = await _settlement_numbers(db, merchant.id, settle_date)
        # F1：percent 物化基数 = live total_sales（复用同一次计算，不重查）。
        shares = await _helper_shares_summary(db, merchant.id, settle_date, numbers["total_sales"])
        return {
            "code": 0,
            "data": {
                "date": settle_date.isoformat(),
                **{
                    key: float(value) if isinstance(value, Decimal) else value
                    for key, value in numbers.items()
                },
                "status": "open",
                **_helper_shares_response_fields(shares),
            },
        }
    # closed：P2-6 优先回显关闭时的完整快照；旧行（snapshot 为 NULL）回退到列值。
    # 注意：列值里的 total_sales 是关闭时的口径快照——净额口径上线后新关的
    # 日结为净销售额（快照含 refunds_total），更早的旧行仍是含退款的销售总额。
    data = {
        "date": settlement.date.isoformat(),
        "total_sales": float(settlement.total_sales),
        "total_payments": float(settlement.total_payments),
        "cash_amount": float(settlement.cash_amount),
        "wechat_amount": float(settlement.wechat_amount),
        "alipay_amount": float(settlement.alipay_amount),
        "card_amount": float(settlement.card_amount),
        "credit_amount": float(settlement.credit_amount),
        "diff_amount": float(settlement.diff_amount),
        "status": settlement.status,
    }
    if settlement.snapshot:
        # 快照含 refunds_total（关闭时完整 numbers 落库），退款合计不丢。
        data.update(settlement.snapshot)
        data.setdefault("refunds_total", 0.0)
    else:
        # QA-18：净额口径上线前的旧行无快照、无 refunds_total 列，补 0 兜底
        # 保证字段恒存在（旧行关闭时未单独统计退款）。
        data["refunds_total"] = 0.0
    # 帮工分账合计为实时聚合（记录型，不影响关闭快照口径），追加在快照
    # update 之后，保证不被快照键覆盖、既有字段一律不动。
    # F1：closed 的 percent 物化基数 = 关闭快照的 total_sales（旧行无快照
    # 回退列值）—— 与 day_settlement_total_sales 的 closed 路径同一取法。
    if settlement.snapshot and settlement.snapshot.get("total_sales") is not None:
        closed_day_sales = _decimal_value(settlement.snapshot["total_sales"]).quantize(
            Decimal("0.01")
        )
    else:
        closed_day_sales = _decimal_value(settlement.total_sales)
    shares = await _helper_shares_summary(db, merchant.id, settle_date, closed_day_sales)
    data.update(_helper_shares_response_fields(shares))
    return {
        "code": 0,
        "data": data,
    }
