"""顾客扫码自助点单 API — 顾客扫码选单 + 摊主确认收款。

一期定位（诚实贴合地摊场景）：自助选单 + 摊主当面收款。不引入线上支付、
不做桌台概念——顾客免登录浏览当日在售菜单、提交『待确认订单』（不扣库存
不动资金），摊主端 POS 确认后才消耗批次库存并转入既有 /pay 收款流程；
拒绝/取消则整单作废：确认前（pending_confirm）无需回补，确认后未付款的
pending 单（B-01）按确认逆操作完整回补批次与库存流水。

端点分两组：
- public_router（prefix /api/v1/customer，无鉴权）：菜单浏览、提交待确认单、
  查下单结果。公开端点一律 (IP+码) 维度滑动窗口限流；响应绝不包含成本/
  利润字段（avg_cost/unit_cost 不出参），无售价的商品不下发（不做
  avg_cost*1.3 估算——估算价依赖成本，同样不外露）。
- pos_router（prefix /api/v1/pos，商户鉴权）：自助单待确认列表、确认（扣
  库存转 pending 走既有收款）、拒绝/取消（pending_confirm 直接作废释放
  预占；pending 已扣库存单回补批次与流水后置 cancelled）。

库存口径复用 app/routers/pos.py 的 FIFO 消耗语义：预占校验与确认扣减都用
consume_batches_fifo_costed 的批次过滤（仅 sellable/near_expiry、sku 过滤 +
无主批次回退），保证「校验通过 → 确认扣减」不出现两端口径漂移。
"""

from __future__ import annotations

import logging
import secrets
import uuid
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.rate_limiter import _get_backend, _get_client_ip
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.batch import BatchLifecycle
from app.models.catalog import ProductSKU
from app.models.customer import CustomerStallCode
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.pos import SaleOrder, SaleOrderItem
from app.models.product import ProductCategory
from app.routers.inventory import get_current_inventory
from app.routers.pos import _generate_order_no, _resolve_product_map, _resolve_sku_map
from app.routers.staff import require_permission, require_role
from app.schemas.common import AnyResponse
from app.services.settlement_guard import ensure_settlement_open


public_router = APIRouter(prefix="/api/v1/customer", tags=["customer-order"])
pos_router = APIRouter(prefix="/api/v1/pos", tags=["pos"])

logger = logging.getLogger(__name__)

# 公开端点限流（IP+码 维度滑动窗口）：菜单/查单读多些，下单收紧。
MENU_RATE_MAX = 60
MENU_RATE_WINDOW_SECONDS = 60
ORDER_RATE_MAX = 10
ORDER_RATE_WINDOW_SECONDS = 60

# 数量上限：与 POS 数量域同口径（quantity > 0 且 ≤ 100000）。
MAX_QUANTITY = Decimal("100000")


class CustomerOrderItemRequest(BaseModel):
    """顾客下单行。服务端定价——顾客不得传单价（schema 无 unit_price 字段）。"""

    product_id: int
    sku_id: uuid.UUID | None = None
    quantity: Decimal = Field(gt=0, le=100000)
    unit: str | None = Field(default=None, max_length=20)


class CustomerOrderRequest(BaseModel):
    items: list[CustomerOrderItemRequest] = Field(min_length=1, max_length=100)
    client_request_id: str = Field(min_length=8, max_length=64)
    note: str | None = Field(default=None, max_length=100)


# ---------------------------------------------------------------------------
# 通用 helpers（金额/限流/码值）
# ---------------------------------------------------------------------------


def _to_decimal(value: object | None) -> Decimal:
    """归一化 DB/pydantic 数值为 Decimal（pos.py _decimal_value 同口径）。"""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, int):
        return Decimal(int(value))
    return Decimal(0)


def _as_uuid(value: object | None) -> uuid.UUID | None:
    """inventory 行的 sku_id 可能是 str/UUID/None，归一化为批次表 join 键。"""
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _menu_rate_key(request: Request, stall_code: str) -> str:
    ip = _get_client_ip(request)
    return f"customer-menu:{ip}:{stall_code}"


def _order_rate_key(request: Request, stall_code: str) -> str:
    ip = _get_client_ip(request)
    return f"customer-order:{ip}:{stall_code}"


async def _hit_rate_limit(key: str, max_count: int, window: int) -> None:
    """公开端点滑动窗口限流（复用登录限流后端 hit，超限 429）。"""
    await _get_backend().hit(key, max_count, window)


async def _require_active_stall(db: AsyncSession, stall_code: str) -> CustomerStallCode:
    """校验点单码有效：不存在/已停用 → 40401（与状态码 404 对齐）。"""
    stall_query = select(CustomerStallCode).where(
        CustomerStallCode.code == stall_code,
        CustomerStallCode.is_active.is_(True),
    )
    stall = await db.scalar(stall_query)
    if not stall:
        raise BizHTTPException(
            status_code=404,
            biz_code=ErrorCode.STALL_CODE_INVALID,
            detail="点单码无效或已停用，请联系摊主获取最新二维码",
        )
    return stall


async def _active_promo_prices(
    db: AsyncSession, merchant_id: uuid.UUID
) -> tuple[dict[uuid.UUID, Decimal], dict[int, Decimal]]:
    """生效中的批次特价（与 inventory/current 同过滤：有量可售 + 窗口内）。"""
    now = utc_now().replace(tzinfo=None)
    promo_query = select(BatchLifecycle)
    promo_query = promo_query.where(BatchLifecycle.merchant_id == merchant_id)
    promo_query = promo_query.where(BatchLifecycle.remaining_qty > 0)
    promo_query = promo_query.where(BatchLifecycle.status.in_(("sellable", "near_expiry")))
    promo_query = promo_query.where(BatchLifecycle.promotion_price.isnot(None))
    promo_query = promo_query.where(
        or_(BatchLifecycle.promotion_start_at.is_(None), BatchLifecycle.promotion_start_at <= now)
    )
    promo_query = promo_query.where(
        or_(BatchLifecycle.promotion_end_at.is_(None), BatchLifecycle.promotion_end_at > now)
    )
    batch_rows = await db.scalars(promo_query)
    batches = batch_rows.all()
    by_sku: dict[uuid.UUID, Decimal] = {}
    by_product: dict[int, Decimal] = {}
    for batch in batches:
        price = _to_decimal(batch.promotion_price).quantize(Decimal("0.01"))
        if batch.sku_id is not None:
            old = by_sku.get(batch.sku_id)
            by_sku[batch.sku_id] = price if old is None else min(old, price)
        else:
            old = by_product.get(batch.product_id)
            by_product[batch.product_id] = price if old is None else min(old, price)
    return by_sku, by_product


def _resolve_customer_price(
    promo_by_sku: dict[uuid.UUID, Decimal],
    promo_by_product: dict[int, Decimal],
    sku_id: uuid.UUID | None,
    product_id: int,
    sku: ProductSKU | None,
    own: ProductSKU | None,
) -> Decimal | None:
    """服务端定价：特价牌（批次特价）> 商户自有 SKU 售价 > 行 SKU 售价。

    无任何已配置售价 → None（该商品不下发顾客菜单；不做成本估算价）。
    """
    promo = promo_by_sku.get(sku_id) if sku_id else promo_by_product.get(product_id)
    if promo is not None:
        return promo
    for candidate in (own, sku):
        if candidate is not None and candidate.default_sale_price is not None:
            return _to_decimal(candidate.default_sale_price).quantize(Decimal("0.01"))
    return None


def _base_price(own: ProductSKU | None, sku: ProductSKU | None) -> Decimal | None:
    """特价时的划线原价：自有 SKU 售价优先，回退行 SKU 售价。"""
    for candidate in (own, sku):
        if candidate is not None and candidate.default_sale_price is not None:
            return _to_decimal(candidate.default_sale_price).quantize(Decimal("0.01"))
    return None


async def _load_menu_items(db: AsyncSession, merchant_id: uuid.UUID) -> dict:
    """顾客菜单数据源：复用 /inventory/current 现有处理器（catalog+促销同源）。

    直接调用既有 `get_current_inventory`，过滤成本字段（avg_cost /
    low_stock_threshold 不下发顾客侧），只保留售价/单位/余量。
    余量（stock_qty）自 2026-11-04 起取批次可用量（_availability_map），
    与下单校验 _available_quantity 同口径——流水口径会出现
    「菜单有余量、下单售罄」漂移。
    """
    inventory_response = await get_current_inventory(merchant_id=merchant_id, db=db)
    inventory_items = (inventory_response.get("data") or []) if inventory_response else []
    availability = await _availability_map(db, merchant_id)
    menu_items: list[dict] = []
    for row in inventory_items:
        # 售价口径与 POS 前端一致（pos.js loadData）：特价牌 > 自有 SKU 价 >
        # 行 SKU 价。/inventory/current 的 sale_price 只含「特价 > 行 SKU 价」，
        # 商户自有 SKU 价需在此并入（与 pos.js 的兜底链路同源）。
        raw_price = row.get("sale_price")
        if raw_price is None:
            raw_price = row.get("own_sku_price")
        if raw_price is None:
            raw_price = row.get("default_sale_price")
        price = _to_decimal(raw_price) if raw_price is not None else None
        if price is None or price <= 0:
            continue  # 无配置售价不下发（不做成本估算价）
        qty = _available_from_map(
            availability,
            row.get("product_id"),
            _as_uuid(row.get("own_sku_id") or row.get("sku_id")),
        )
        if qty <= 0:
            continue  # 批次口径无可用余量不下发（与下单校验同源）
        original_price = None
        if row.get("promotion_price") is not None:
            # 特价牌划线原价：自有 SKU 价 > 行 SKU 价
            original_price = row.get("own_sku_price") or row.get("default_sale_price")
        menu_items.append(
            {
                "product_id": row.get("product_id"),
                "sku_id": row.get("own_sku_id") or row.get("sku_id"),
                "name": row.get("own_sku_name") or row.get("sku_name") or row.get("product_name"),
                "unit": row.get("unit") or "斤",
                "price": float(price),
                "original_price": original_price,
                "stock_qty": round(float(qty), 1),
            }
        )
    # 品类分组（product_categories.category_group），无分组归「在售商品」。
    product_ids = {it["product_id"] for it in menu_items if it.get("product_id") is not None}
    if product_ids:
        group_query = select(ProductCategory).where(ProductCategory.id.in_(product_ids))
        group_rows = await db.scalars(group_query)
        groups_by_id = {p.id: p.category_group for p in group_rows.all()}
    else:
        groups_by_id = {}
    seen: set[str] = set()
    categories: list[str] = []
    for it in menu_items:
        group = groups_by_id.get(it["product_id"]) or "在售商品"
        it["group"] = group
        if group not in seen:
            seen.add(group)
            categories.append(group)
    menu_items.sort(key=lambda it: (it["group"], it["name"]))
    return {"items": menu_items, "categories": categories}


async def _available_quantity(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    product_id: int,
    sku_id: uuid.UUID | None,
) -> Decimal:
    """某商品当前可售量（批次口径，与 consume_batches_fifo_costed 同过滤）。

    sku 过滤无余量时按 merchant+product 回退（无主批次），与 POS 开单
    fallback_to_unowned=True 口径一致，避免「菜单有货、确认时 409」漂移。
    """
    owned_base = select(func.coalesce(func.sum(BatchLifecycle.remaining_qty), 0)).where(
        BatchLifecycle.merchant_id == merchant_id,
        BatchLifecycle.remaining_qty > 0,
        BatchLifecycle.status.in_(("sellable", "near_expiry")),
    )
    if sku_id is not None:
        sku_owned_query = owned_base.where(BatchLifecycle.sku_id == sku_id)
        total = _to_decimal(await db.scalar(sku_owned_query))
        if total > 0:
            return total
        orphan_query = owned_base.where(
            BatchLifecycle.product_id == product_id,
            BatchLifecycle.sku_id.is_(None),
        )
        orphan = _to_decimal(await db.scalar(orphan_query))
        return total + orphan
    product_owned_query = owned_base.where(BatchLifecycle.product_id == product_id)
    return _to_decimal(await db.scalar(product_owned_query))


async def _availability_map(db: AsyncSession, merchant_id: uuid.UUID) -> dict:
    """全商户批次可用量一次聚合（菜单展示与下单校验同口径，修复 2026-11-04 口径漂移）。

    此前菜单 stock_qty 用库存流水口径（SUM(inventory_records.quantity)）、下单校验用
    批次口径（_available_quantity），演示库「菜单有余量、下单全售罄」。现菜单改用本
    聚合，语义与 _available_quantity 逐条等价（sku 优先 + 无主回退）：
      - sku_total[sku_id]：该 SKU 自有批次余量
      - product_total[product_id]：该产品全部批次余量（含 sku 批次与无主批次）
      - orphan_total[product_id]：该产品无主批次余量
    两处口径今后必须同步修改（pytest test_menu_stock_matches_order_check 兜底）。
    """
    rows = (
        await db.execute(
            select(
                BatchLifecycle.sku_id,
                BatchLifecycle.product_id,
                func.coalesce(func.sum(BatchLifecycle.remaining_qty), 0).label("qty"),
            )
            .where(
                BatchLifecycle.merchant_id == merchant_id,
                BatchLifecycle.remaining_qty > 0,
                BatchLifecycle.status.in_(("sellable", "near_expiry")),
            )
            .group_by(BatchLifecycle.sku_id, BatchLifecycle.product_id)
        )
    ).all()
    sku_total: dict[uuid.UUID, Decimal] = {}
    product_total: dict[int, Decimal] = {}
    orphan_total: dict[int, Decimal] = {}
    for sku_id, product_id, qty in rows:
        q = _to_decimal(qty)
        product_total[product_id] = product_total.get(product_id, Decimal(0)) + q
        if sku_id is None:
            orphan_total[product_id] = orphan_total.get(product_id, Decimal(0)) + q
        else:
            sku_total[sku_id] = sku_total.get(sku_id, Decimal(0)) + q
    return {"sku": sku_total, "product": product_total, "orphan": orphan_total}


def _available_from_map(availability: dict, product_id: int, sku_id: uuid.UUID | None) -> Decimal:
    """从 _availability_map 取单商品可用量，分支语义与 _available_quantity 一致。"""
    if sku_id is not None:
        sku_qty = availability["sku"].get(sku_id, Decimal(0))
        if sku_qty > 0:
            return sku_qty
        return sku_qty + availability["orphan"].get(product_id, Decimal(0))
    return availability["product"].get(product_id, Decimal(0))


# ---------------------------------------------------------------------------
# 顾客侧：菜单 / 下单 / 查单（免登录）
# ---------------------------------------------------------------------------


@public_router.get("/{stall_code}/menu", response_model=AnyResponse)
async def get_customer_menu(
    stall_code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """顾客扫码看摊位当日在售菜单（免登录，只露售价不露成本）。"""
    await _hit_rate_limit(
        _menu_rate_key(request, stall_code), MENU_RATE_MAX, MENU_RATE_WINDOW_SECONDS
    )
    stall = await _require_active_stall(db, stall_code)
    merchant = await db.get(Merchant, stall.merchant_id)
    if not merchant:
        raise BizHTTPException(
            status_code=404,
            biz_code=ErrorCode.STALL_CODE_INVALID,
            detail="摊位不存在，请联系摊主获取最新二维码",
        )
    menu = await _load_menu_items(db, stall.merchant_id)
    return {
        "code": 0,
        "data": {
            "stall_name": merchant.name,
            "code": stall_code,
            "categories": menu["categories"],
            "items": menu["items"],
        },
    }


def _customer_order_data(
    order: SaleOrder, *, duplicate: bool = False, items: list[dict] | None = None
) -> dict:
    status_label = {
        "pending_confirm": "待摊主确认",
        "cancelled": "摊主未接单",
        "pending": "摊主已接单，请到摊前付款",
        "paid": "已完成",
        "credit": "已完成（赊账）",
        "partial": "部分收款",
        "partial_refund": "部分退款",
        "refunded": "已退款",
        "held": "备货中",
    }.get(order.status, order.status)
    return {
        "order_id": str(order.id),
        "order_no": order.order_no,
        "status": order.status,
        "status_label": status_label,
        "total_amount": float(order.total_amount),
        # 商品明细：顾客核对「买了什么、几斤」；售罄被拒时也能定位问题商品。
        # 只含售价/数量口径，成本字段不出公开端（模块头约束）。
        "items": items or [],
        "note": order.note,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "duplicate": duplicate,
    }


async def _customer_order_items_payload(db: AsyncSession, order: SaleOrder) -> list[dict]:
    """订单行明细（与摊主侧 customer-pending 列表同字段口径，不含成本）。"""
    rows = (await db.scalars(select(SaleOrderItem).where(SaleOrderItem.order_id == order.id))).all()
    product_ids = {row.product_id for row in rows if row.product_id is not None}
    product_map = await _resolve_product_map(db, product_ids) if product_ids else {}
    return [
        {
            "product_id": row.product_id,
            "product_name": (
                product_map[row.product_id].name
                if row.product_id is not None and row.product_id in product_map
                else "商品"
            ),
            "quantity": float(row.quantity),
            "unit": row.unit,
            "unit_price": float(row.unit_price) if row.unit_price is not None else None,
            "total_amount": float(row.total_amount) if row.total_amount is not None else None,
        }
        for row in rows
    ]


@public_router.post("/{stall_code}/orders", response_model=AnyResponse)
async def create_customer_order(
    stall_code: str,
    body: CustomerOrderRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """顾客提交『待确认订单』：幂等创建 pending_confirm 单，不扣库存不动资金。"""
    await _hit_rate_limit(
        _order_rate_key(request, stall_code), ORDER_RATE_MAX, ORDER_RATE_WINDOW_SECONDS
    )
    stall = await _require_active_stall(db, stall_code)
    merchant_id = stall.merchant_id

    # 幂等回查：同商户同 client_request_id 直接重放既有单。
    idem_query = select(SaleOrder).where(
        SaleOrder.merchant_id == merchant_id,
        SaleOrder.customer_request_id == body.client_request_id,
    )
    existing = await db.scalar(idem_query)
    if existing:
        items = await _customer_order_items_payload(db, existing)
        return {"code": 0, "data": _customer_order_data(existing, duplicate=True, items=items)}

    product_ids = {item.product_id for item in body.items}
    product_map = await _resolve_product_map(db, product_ids)
    missing = product_ids - set(product_map)
    if missing:
        raise HTTPException(status_code=400, detail="包含已下架商品，请刷新菜单重选")

    supplied_sku_ids = {item.sku_id for item in body.items if item.sku_id}
    sku_map = await _resolve_sku_map(db, merchant_id, supplied_sku_ids)
    if supplied_sku_ids - set(sku_map):
        raise HTTPException(status_code=400, detail="所选商品已下架或不存在，请刷新菜单重选")

    menu = await _load_menu_items(db, merchant_id)
    menu_by_key: dict[tuple[int, uuid.UUID | None], dict] = {}
    menu_by_pid: dict[int, dict] = {}
    for it in menu["items"]:
        pid = it["product_id"]
        it_sku_id = _as_uuid(it.get("sku_id"))
        menu_by_key[(pid, it_sku_id)] = it
        menu_by_pid.setdefault(pid, it)

    # 先全量校验（在售 / 有配置售价 / 按 (product_id, sku_id) 聚合后的库存预占校验），
    # 再写单，杜绝重复行超卖与半写状态。
    plan: list[dict] = []
    gross_total = Decimal("0")
    requested_qty_by_key: dict[tuple[int, uuid.UUID | None], Decimal] = {}
    key_meta: dict[tuple[int, uuid.UUID | None], tuple[str, str]] = {}
    for item in body.items:
        product = product_map[item.product_id]
        if item.sku_id is not None:
            menu_item = menu_by_key.get((item.product_id, item.sku_id))
            if menu_item is None:
                fallback_item = menu_by_pid.get(item.product_id)
                if fallback_item and _as_uuid(fallback_item.get("sku_id")) is None:
                    menu_item = fallback_item
        else:
            menu_item = menu_by_pid.get(item.product_id)
        if not menu_item:
            raise HTTPException(status_code=400, detail=product.name + "今日已售罄或未上架")
        qty = item.quantity.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if qty <= 0:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.QUANTITY_INVALID,
                detail=product.name + "数量必须大于0",
            )
        if qty > MAX_QUANTITY:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.QUANTITY_INVALID,
                detail=product.name + "数量超出上限",
            )
        price = Decimal(str(menu_item["price"])) if menu_item["price"] is not None else None
        if price is None or price <= 0:
            raise HTTPException(status_code=400, detail=product.name + "暂未设置售价，请联系摊主")
        effective_sku_id: uuid.UUID | None = None
        if item.sku_id:
            effective_sku_id = item.sku_id
        elif menu_item.get("sku_id"):
            effective_sku_id = uuid.UUID(str(menu_item["sku_id"]))
        stock_key = (product.id, effective_sku_id)
        requested_qty_by_key[stock_key] = requested_qty_by_key.get(stock_key, Decimal("0")) + qty
        key_meta.setdefault(stock_key, (product.name, str(menu_item["unit"])))
        line_total = (qty * price).quantize(Decimal("0.01"))
        gross_total += line_total
        plan.append(
            {
                "product_id": product.id,
                "sku_id": effective_sku_id,
                "quantity": qty,
                "unit": str(menu_item["unit"]),
                "unit_price": price,
                "total_amount": line_total,
            }
        )

    for (pid, sku_id), total_req_qty in requested_qty_by_key.items():
        available = await _available_quantity(db, merchant_id, pid, sku_id)
        if available < total_req_qty:
            prod_name, unit_label = key_meta[(pid, sku_id)]
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.INSUFFICIENT_STOCK,
                detail=(prod_name + "已售罄或库存不足，剩余" + str(available) + unit_label),
            )

    order = SaleOrder(
        merchant_id=merchant_id,
        order_no=_generate_order_no(),
        status="pending_confirm",
        source="customer",
        customer_request_id=body.client_request_id,
        # A3-02：落签发码，查单时作为第二因子（历史 NULL 单保持旧行为）。
        source_stall_code=stall_code,
        note=_sanitize_display_name(body.note) or None,
    )
    db.add(order)
    try:
        await db.flush()
    except IntegrityError:
        # 并发同 client_request_id：唯一约束在 flush 即触发，回滚后重查赢家单。
        await db.rollback()
        idem_query = select(SaleOrder).where(
            SaleOrder.merchant_id == merchant_id,
            SaleOrder.customer_request_id == body.client_request_id,
        )
        existing = await db.scalar(idem_query)
        if existing:
            items = await _customer_order_items_payload(db, existing)
            return {"code": 0, "data": _customer_order_data(existing, duplicate=True, items=items)}
        raise

    for row in plan:
        db.add(
            SaleOrderItem(
                id=uuid.uuid4(),
                order_id=order.id,
                merchant_id=merchant_id,
                sku_id=row["sku_id"],
                product_id=row["product_id"],
                quantity=row["quantity"],
                unit=row["unit"],
                unit_price=row["unit_price"],
                total_amount=row["total_amount"],
            )
        )
    order.total_amount = gross_total.quantize(Decimal("0.01"))
    await db.commit()
    await db.refresh(order)
    items = await _customer_order_items_payload(db, order)
    return {"code": 0, "data": _customer_order_data(order, items=items)}


@public_router.get("/{stall_code}/orders/{order_id}", response_model=AnyResponse)
async def get_customer_order_status(
    stall_code: str,
    order_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """顾客查下单结果（商户 + 订单号 + 签发码限定，防枚举；只回状态相关字段）。

    A3-02（修复 BUG-039）：下单时已在 SaleOrder.source_stall_code 落签发码，
    查单时若该列非空则要求与路径 stall_code 匹配——持同商户其它有效码 +
    已知 order_id 不再能查询他人订单。为兼容存量，``source_stall_code`` 为
    NULL 的历史订单保持旧行为（仅商户 + 订单号 + source 限定），不破坏现有
    前端查单。不匹配一律 404（不泄露订单是否存在）。
    """
    await _hit_rate_limit(
        _menu_rate_key(request, stall_code), MENU_RATE_MAX, MENU_RATE_WINDOW_SECONDS
    )
    stall = await _require_active_stall(db, stall_code)
    status_query = select(SaleOrder).where(
        SaleOrder.id == order_id,
        SaleOrder.merchant_id == stall.merchant_id,
        SaleOrder.source == "customer",
    )
    order = await db.scalar(status_query)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    # A3-02：第二因子——新单校验签发码；NULL 历史单跳过（旧行为）。
    if order.source_stall_code is not None and order.source_stall_code != stall_code:
        raise HTTPException(status_code=404, detail="订单不存在")
    items = await _customer_order_items_payload(db, order)
    return {"code": 0, "data": _customer_order_data(order, items=items)}


# ---------------------------------------------------------------------------
# 摊主侧（POS）：待确认列表 / 确认 / 拒绝
# ---------------------------------------------------------------------------


@pos_router.get("/orders/customer-pending", response_model=AnyResponse)
async def list_customer_pending_orders(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：顾客端敏感操作补角色门禁（reset 另收窄到 owner/manager）。
    _perm=Depends(require_permission("credit_sale")),
):
    """摊主端『自助单』待确认列表（含行明细与商品名，供一键确认前核对）。"""
    pending_query = select(SaleOrder).where(
        SaleOrder.merchant_id == merchant.id,
        SaleOrder.status == "pending_confirm",
        SaleOrder.source == "customer",
    )
    pending_query = pending_query.order_by(SaleOrder.created_at.desc())
    orders = (await db.scalars(pending_query)).all()
    order_ids = [o.id for o in orders]
    items_by_order: dict[uuid.UUID, list[SaleOrderItem]] = {}
    if order_ids:
        items_query = select(SaleOrderItem).where(SaleOrderItem.order_id.in_(order_ids))
        items_rows = await db.scalars(items_query)
        for row in items_rows.all():
            items_by_order.setdefault(row.order_id, []).append(row)

    product_ids = {
        item.product_id
        for items in items_by_order.values()
        for item in items
        if item.product_id is not None
    }
    product_map = await _resolve_product_map(db, product_ids)

    result = []
    for order in orders:
        items = items_by_order.get(order.id, [])
        result.append(
            {
                "order_id": str(order.id),
                "order_no": order.order_no,
                "total_amount": float(order.total_amount),
                "item_count": len(items),
                "customer_note": order.note,
                "created_at": order.created_at.isoformat() if order.created_at else None,
                "items": [
                    {
                        "item_id": str(item.id),
                        "product_id": item.product_id,
                        "product_name": (
                            product_map[item.product_id].name
                            if item.product_id is not None and item.product_id in product_map
                            else "商品"
                        ),
                        "quantity": float(item.quantity),
                        "unit": item.unit,
                        "unit_price": (
                            float(item.unit_price) if item.unit_price is not None else None
                        ),
                        "total_amount": (
                            float(item.total_amount) if item.total_amount is not None else None
                        ),
                    }
                    for item in items
                ],
            }
        )
    return {"code": 0, "data": result}


@pos_router.post("/orders/{order_id}/customer-confirm", response_model=AnyResponse)
async def confirm_customer_order(
    order_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：顾客端敏感操作补角色门禁（reset 另收窄到 owner/manager）。
    _perm=Depends(require_permission("credit_sale")),
):
    """摊主确认自助单：扣批次库存（FIFO）→ 转 pending 走既有 /pay 收款流程。"""
    # 锁序：Merchant 行锁（日结守卫）最先，再订单行锁，再批次（见 settlement_guard）。
    await ensure_settlement_open(db, merchant.id)
    lock_query = (
        select(SaleOrder)
        .where(SaleOrder.id == order_id, SaleOrder.merchant_id == merchant.id)
        .with_for_update()
    )
    order = await db.scalar(lock_query)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status != "pending_confirm" or order.source != "customer":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"该单不是待确认的自助单（当前状态: {order.status}）",
        )
    items_query = select(SaleOrderItem).where(SaleOrderItem.order_id == order.id)
    items_rows = await db.scalars(items_query)
    items = items_rows.all()
    if not items:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="自助单内无商品，请拒绝该单",
        )

    from app.core.idempotency import short_idem_key
    from app.services.batch import consume_batches_fifo_costed

    # 逐行消耗批次（与取回挂单同口径：sku 过滤 + 无主批次回退）。
    # 任一行库存不足即整体 409（未 commit，此前行的消耗随事务回滚）。
    for item in items:
        if item.product_id is None:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.STATE_CONFLICT,
                detail="订单行缺少商品关联，请联系管理员修复",
            )
        consumption = await consume_batches_fifo_costed(
            db,
            merchant.id,
            item.product_id,
            item.quantity,
            sku_id=item.sku_id,
            fallback_to_unowned=True,
        )
        consumed = consumption["quantity"]
        if consumed < item.quantity:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.INSUFFICIENT_STOCK,
                detail=(
                    f"库存不足，无法接单：需要{item.quantity}{item.unit}，"
                    f"可售{consumed}{item.unit}。可拒绝该单后按实际库存重开"
                ),
            )
        cost_complete = consumed > 0 and consumption["missing_cost_quantity"] == 0
        fifo_unit_cost = (
            (consumption["total_cost"] / consumed).quantize(Decimal("0.01"))
            if cost_complete
            else None
        )
        item.unit_cost = fifo_unit_cost
        db.add(
            InventoryRecord(
                merchant_id=merchant.id,
                product_id=item.product_id,
                sku_id=item.sku_id,
                quantity=-item.quantity,
                unit=item.unit,
                unit_cost=fifo_unit_cost,
                unit_price=item.unit_price,
                total_amount=item.total_amount,
                event_type="sale",
                event_time=utc_now(),
                source="customer",
                notes=f"订单 {order.order_no}（顾客自助单）",
                idempotency_key=short_idem_key("sale-customer", order.id, item.id),
                client_id=order.customer_request_id,
                client_reference=order.order_no,
            )
        )

    order.status = "pending"  # 转入既有收款/出餐/日结流程
    await db.commit()
    await db.refresh(order)
    return {
        "code": 0,
        "message": "已接单，待收款",
        "data": {"order_id": str(order.id), "order_no": order.order_no, "status": order.status},
    }


@pos_router.post("/orders/{order_id}/customer-reject", response_model=AnyResponse)
async def reject_customer_order(
    order_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：顾客端敏感操作补角色门禁（reset 另收窄到 owner/manager）。
    _perm=Depends(require_permission("credit_sale")),
):
    """摊主拒绝/取消自助单（B-01：复用现有端点解出 pending 死角）。

    - ``pending_confirm``（摊主确认前，未扣库存）：直接置 cancelled 释放预占，
      保持旧行为。
    - ``pending``（已确认、已按 FIFO 扣批次库存并写了 sale 流水、但顾客未付款
      跑单）：此前 DELETE/退款/拒绝三条路径全 409，是不可逆死角。此处按
      ``confirm_customer_order`` 的逆操作完整回滚——逐行回补批次余量、冲销
      该单写入的 sale 库存流水，再置 cancelled，使账实回到确认前状态。

    前端被要求复用现有端点，故在 customer-reject 内放宽状态前置条件并补回滚，
    不新增端点：``POST /api/v1/pos/orders/{order_id}/customer-reject``。
    """
    # 与取消挂单同口径：日结 close 窗口内不得改变业务状态（N8）。
    await ensure_settlement_open(db, merchant.id)
    reject_query = (
        select(SaleOrder)
        .where(SaleOrder.id == order_id, SaleOrder.merchant_id == merchant.id)
        .with_for_update()
    )
    order = await db.scalar(reject_query)
    if not order:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.status not in ("pending_confirm", "pending") or order.source != "customer":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"该单不是可拒绝/取消的自助单（当前状态: {order.status}）",
        )

    rolled_back = order.status == "pending"
    if rolled_back:
        # 与 confirm_customer_order 对称：confirm 逐行扣批次 + 写 sale 流水，
        # 这里逐行回补批次 + 删除对应 sale 流水（幂等键逐字一致）。
        # 用 rollback_batch_on_void（sale void 语义）按 reverse-FIFO 把余量
        # 精确回补到被消耗的原批次，避免 return_to_batches 在 sku_id 与无主
        # 批次不匹配时创建 surplus 新批次；随后冲销该 sale 流水。
        from app.core.idempotency import short_idem_key
        from app.services.batch import rollback_batch_on_void

        items = (
            await db.scalars(select(SaleOrderItem).where(SaleOrderItem.order_id == order.id))
        ).all()
        for item in items:
            if item.product_id is None:
                continue
            sale_key = short_idem_key("sale-customer", order.id, item.id)
            sale_record = await db.scalar(
                select(InventoryRecord).where(
                    InventoryRecord.merchant_id == merchant.id,
                    InventoryRecord.idempotency_key == sale_key,
                )
            )
            if sale_record is not None:
                await rollback_batch_on_void(db, merchant.id, item.product_id, sale_record)
                await db.delete(sale_record)

    order.status = "cancelled"
    await db.commit()
    return {
        "code": 0,
        "message": "已取消该自助单并回补库存" if rolled_back else "已拒绝该自助单",
        "data": {"order_id": str(order.id), "status": "cancelled", "rolled_back": rolled_back},
    }


# ---------------------------------------------------------------------------
# 摊主侧（POS）：点单码管理（查询/轮换/二维码图片）
# ---------------------------------------------------------------------------


def _generate_stall_code() -> str:
    """生成 12 位 URL 安全码值（secrets，不含易混淆字符 0O1lI）。"""
    alphabet = "23456789abcdefghijkmnpqrstuvwxyz"
    return "".join(secrets.choice(alphabet) for _ in range(12))


async def _get_or_create_stall_code(db: AsyncSession, merchant_id: uuid.UUID) -> CustomerStallCode:
    """取商户当前有效点单码；首次访问自动签发（幂等）。"""
    stall = await db.scalar(
        select(CustomerStallCode).where(
            CustomerStallCode.merchant_id == merchant_id,
            CustomerStallCode.is_active.is_(True),
        )
    )
    if stall:
        return stall
    stall = CustomerStallCode(merchant_id=merchant_id, code=_generate_stall_code(), is_active=True)
    db.add(stall)
    try:
        await db.commit()
    except IntegrityError:
        # 码值撞车（概率极低）：回滚重签一次。
        await db.rollback()
        stall = CustomerStallCode(
            merchant_id=merchant_id, code=_generate_stall_code(), is_active=True
        )
        db.add(stall)
        await db.commit()
    await db.refresh(stall)
    return stall


@pos_router.get("/customer-stall-code", response_model=AnyResponse)
async def get_stall_code(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：顾客端敏感操作补角色门禁（reset 另收窄到 owner/manager）。
    _perm=Depends(require_permission("credit_sale")),
):
    """摊主查当前点单码（首次访问自动签发；is_active=False 的历史码不返回）。

    qr_url（2026-11-14 补充）：CUSTOMER_QR_BASE_URL 已配置时下发「备案 H5 前缀
    ?code=<码>」完整 URL，供客户端海报等前端绘图场景编码真实入口；未配置时为
    None —— 客户端据此拒绝生成任何占位域名二维码（fail-closed，同 qr-image
    端点 503 口径），杜绝「QT-假码 + 假域名」海报被打印出去。
    """
    stall = await _get_or_create_stall_code(db, merchant.id)
    qr_base = (settings.customer_qr_base_url or "").rstrip("/")
    return {
        "code": 0,
        "data": {
            "code": stall.code,
            "is_active": bool(stall.is_active),
            "created_at": stall.created_at.isoformat() if stall.created_at else None,
            "qr_url": (qr_base + "?code=" + stall.code) if qr_base else None,
        },
    }


@pos_router.post("/customer-stall-code/reset", response_model=AnyResponse)
async def reset_stall_code(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：重置点单码会让全部已投放二维码失效，属高影响破坏性操作，
    # 收窄到 owner/manager（收银员等角色即使有 credit_sale 也不得执行）。
    _perm=Depends(require_role("owner", "manager")),
):
    """轮换点单码：旧行立即停用（旧海报扫码失效），签发新码。"""
    old_rows = await db.scalars(
        select(CustomerStallCode).where(
            CustomerStallCode.merchant_id == merchant.id,
            CustomerStallCode.is_active.is_(True),
        )
    )
    for old in old_rows.all():
        old.is_active = False
    stall = CustomerStallCode(merchant_id=merchant.id, code=_generate_stall_code(), is_active=True)
    db.add(stall)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        stall = CustomerStallCode(
            merchant_id=merchant.id, code=_generate_stall_code(), is_active=True
        )
        db.add(stall)
        await db.commit()
    await db.refresh(stall)
    return {
        "code": 0,
        "message": "点单码已轮换，旧二维码立即失效",
        "data": {
            "code": stall.code,
            "is_active": bool(stall.is_active),
            "created_at": stall.created_at.isoformat() if stall.created_at else None,
        },
    }


@pos_router.get("/customer-stall-code/qrcode")
async def get_stall_code_qr_image(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # A3-03：顾客端敏感操作补角色门禁（reset 另收窄到 owner/manager）。
    _perm=Depends(require_permission("credit_sale")),
):
    """返回摊位点单二维码 PNG（内容 = 备案 H5 规则前缀 ?code=<stall_code>）。

    与 food_safety.trace_qr_image 同款 fail-closed 口径：未配置
    CUSTOMER_QR_BASE_URL 时拒绝生成占位域名二维码（印出去即无效页）。
    微信「扫普通链接二维码打开小程序」按 mp 后台配置的二维码规则映射到
    pkg-customer/pages/menu/menu 顾客页；menu.js 解析 options.q 取 code。
    """
    import io

    import qrcode

    stall = await _get_or_create_stall_code(db, merchant.id)
    qr_base = (settings.customer_qr_base_url or "").rstrip("/")
    if not qr_base:
        raise HTTPException(
            status_code=503,
            detail=(
                "点单二维码未配置：请设置环境变量 CUSTOMER_QR_BASE_URL（备案 H5 规则前缀）后再打印"
            ),
        )
    qr_url = qr_base + "?code=" + stall.code

    qr = qrcode.QRCode(
        version=2,
        error_correction=qrcode.constants.ERROR_CORRECT_H,  # 高纠错，允许贴纸磨损
        box_size=10,
        border=2,
    )
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#123D30", back_color="#FFFFFF")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")
