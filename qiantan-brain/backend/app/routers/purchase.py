"""Purchase list API — AI recommendation → acceptance → batch → payable → payment → statement.

阶段A 采购验收闭环:
  POST   /from-advice             AI建议生成采购单
  GET    /today                   今日采购清单
  PUT    /item/{id}               修改采购项
  DELETE /item/{id}               取消采购项
  POST   /{id}/acceptance         记录到货验收
  POST   /{id}/acceptance/confirm 确认验收 → 批次入库+库存+应付
  POST   /supplier-payment        向供应商付款
  POST   /items/{id}/return       退货给供应商
"""

import hashlib
import uuid
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.idempotency import short_idem_key
from app.core.pagination import sanitize_limit, sanitize_page
from app.core.security import get_current_merchant
from app.core.timezone import utc_now, utc_today_start
from app.database import get_db
from app.models.accounts import SupplierPayable
from app.models.audit import AuditLog
from app.models.catalog import ProductAlias, ProductSKU, Supplier
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.models.purchase import PurchaseItem, PurchaseList
from app.models.recommendation import Recommendation
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse
from app.schemas.purchase import (
    ConfirmAcceptanceRequest,
    PurchaseItemUpdateRequest,
    PurchaseReturnRequest,
    RecordAcceptanceRequest,
    SupplierPaymentRequest,
)
from app.services.accounts_service import (
    get_supplier_balance,
    record_supplier_payable_from_purchase,
    record_supplier_payment,
)
from app.services.batch import create_batch, reduce_batches_on_purchase_return
from app.services.settlement_guard import ensure_settlement_open
from app.services.sku_service import resolve_sku_id


router = APIRouter(prefix="/api/v1/purchase", tags=["purchase"])

# 合法状态转换
VALID_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"confirmed", "cancelled"},
    "confirmed": {"partial_arrival", "accepted", "cancelled"},
    "partial_arrival": {"partial_arrival", "accepted", "cancelled"},
    "accepted": {"stored", "cancelled"},
    "stored": {"completed", "returned"},
    "completed": set(),
    "returned": set(),
    "cancelled": set(),
}


def _validate_transition(current: str, target: str) -> None:
    allowed = VALID_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"不允许从 {current} 转换到 {target}，允许: {sorted(allowed)}",
        )


def _set_status(plist: PurchaseList, target: str) -> None:
    """采购清单状态统一写入口（B-05：接线状态机）。

    此前 VALID_TRANSITIONS / _validate_transition 定义后 0 调用，散落 6 处
    ``plist.status = ...`` 全是直接赋值绕过状态机。这里收口：所有主链状态
    变更先过校验，非法流转统一 409。legacy /{list_id}/confirm 的历史跳步链
    （confirmed→stored，不在表内）按 N6 B-06 用显式白名单守卫，不走本函数。
    """
    _validate_transition(plist.status, target)
    plist.status = target


async def _get_product_map(db: AsyncSession, product_ids: set[int]) -> dict[int, ProductCategory]:
    if not product_ids:
        return {}
    products = (
        (await db.execute(select(ProductCategory).where(ProductCategory.id.in_(product_ids))))
        .scalars()
        .all()
    )
    return {p.id: p for p in products}


def _to_d(v) -> Decimal:
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def _parse_user_cost(raw: dict) -> Decimal | None:
    """解析手动录入的进价（兼容 cost / actual_unit_cost 字段）。

    缺失/空/非数字 → None（由调用方回退默认价）；负数为显式非法输入 →
    422「采购单价不能为负」（X3 2026-10-04：此前负数被静默丢弃回落品类
    默认价，摊主真实成本数据无提示丢失，毛利分析全链路失真）。
    """
    user_cost_raw = raw.get("cost", raw.get("actual_unit_cost"))
    if user_cost_raw in (None, ""):
        return None
    try:
        cand = _to_d(user_cost_raw)
    except Exception:
        return None
    if cand < 0:
        raise HTTPException(status_code=422, detail="采购单价不能为负")
    return cand if cand > 0 else None


# QA 2026-10-03：采购数量/金额上限 —— 数量与语音记账数量上限 10 万对齐
# （voice.py「数量不能超过 100000」）；单价/单项金额与费用金额、SKU 售价
# 100 万口径对齐（expense.MAX_EXPENSE_AMOUNT / catalog._MAX_SALE_PRICE）。
# 此前 from-advice 的 cost=1e12 可直接入库，污染台账/应付/月报全链路。
MAX_PURCHASE_QTY = Decimal("100000")
MAX_PURCHASE_UNIT_COST = Decimal("1000000")
MAX_PURCHASE_LINE_TOTAL = Decimal("1000000")


def _validate_purchase_amounts(
    qty: Decimal | None = None,
    unit_cost: Decimal | None = None,
    line_total: Decimal | None = None,
) -> None:
    """采购数量/单价/单项金额边界校验，越界抛 422（from-advice 与 PUT /item 共用）。

    三个入参互相独立，只校验调用方给出的项：qty>0 的语义各入口不同
    （from-advice 沿用既有 unmatched 400、PUT /item 由 Pydantic ge=0 允许
    0 值修正），故此处只统一拦边界，避免同一套口径复制多处漂移。
    X3（2026-10-04）：补单价下限 —— 负成本与超上限同样污染台账/应付/毛利
    （验收 schema 虽有 ge=0，from-advice 走裸 dict 不经 schema，须在此兜底；
    offline-sync purchase 分支按 RA-10 取绝对值后传入，不受影响）。
    """
    if qty is not None and qty > MAX_PURCHASE_QTY:
        raise HTTPException(status_code=422, detail="采购数量超出上限（≤10万）")
    if unit_cost is not None and unit_cost < 0:
        raise HTTPException(status_code=422, detail="采购单价不能为负")
    if unit_cost is not None and unit_cost > MAX_PURCHASE_UNIT_COST:
        raise HTTPException(status_code=422, detail="采购单价超出上限（≤100万）")
    if line_total is not None and line_total > MAX_PURCHASE_LINE_TOTAL:
        raise HTTPException(status_code=422, detail="采购金额超出上限（单项≤100万）")


async def _load_merchant_skus_by_name(
    db: AsyncSession, merchant_id: uuid.UUID, names: set[str]
) -> dict[str, ProductSKU]:
    """QA-05：按名称（含别名）加载商户自有 SKU，供手动采购录入优先匹配。

    C 实证：摊主在商品管理新建「红富士苹果」后，采购手动录入报
    「商品目录中未找到」——旧逻辑只查全局种子 ProductCategory，不查商户
    product_skus。此处带 merchant 过滤查标准名 + 别名，命中则可入采购单；
    未命中时由调用方回退现有品类逻辑（A/B 商户流程不受影响）。
    """
    if not names:
        return {}
    by_name: dict[str, ProductSKU] = {}
    sku_rows = (
        (
            await db.execute(
                select(ProductSKU).where(
                    ProductSKU.merchant_id == merchant_id,
                    ProductSKU.is_active == True,  # noqa: E712
                    ProductSKU.name.in_(names),
                )
            )
        )
        .scalars()
        .all()
    )
    for sku in sku_rows:
        by_name[sku.name] = sku
    alias_rows = (
        (
            await db.execute(
                select(ProductAlias).where(
                    ProductAlias.merchant_id == merchant_id,
                    ProductAlias.alias.in_(names),
                )
            )
        )
        .scalars()
        .all()
    )
    if alias_rows:
        alias_skus = (
            (
                await db.execute(
                    select(ProductSKU).where(
                        ProductSKU.id.in_({a.sku_id for a in alias_rows}),
                        ProductSKU.is_active == True,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        alias_sku_map = {s.id: s for s in alias_skus}
        for alias in alias_rows:
            alias_sku = alias_sku_map.get(alias.sku_id)
            if alias_sku is not None:
                # 标准名优先，别名仅在未占用时登记
                by_name.setdefault(alias.alias, alias_sku)
    return by_name


async def _ensure_category_for_sku(db: AsyncSession, sku: ProductSKU) -> ProductCategory:
    """QA-05：商户 SKU 命中后找到/补建同名品类，满足 purchase_items.product_id 外键。

    product_categories 是全局表且 name 唯一：同名品类已存在（其他商户先建、
    离线补账兜底建）时直接复用；否则按 SKU 档案补建，保证后续验收 confirm
    经 resolve_sku_id 能回链到同一商户 SKU（QA-35）。
    """
    cat = await db.scalar(select(ProductCategory).where(ProductCategory.name == sku.name))
    if cat is not None:
        return cat
    cat = ProductCategory(
        name=sku.name,
        unit=sku.canonical_unit or "斤",
        shelf_life_hours=sku.shelf_life_hours or 72,
        category_group=sku.category_group or "其他",
        default_price=sku.default_sale_price,
        is_active=True,
    )
    db.add(cat)
    await db.flush()
    return cat


# ---------------------------------------------------------------------------
# AI建议 → 采购单
# ---------------------------------------------------------------------------


@router.post("/from-advice", response_model=AnyResponse)
async def create_from_advice(
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权下单/验收/退货）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Generate or extend today's purchase list from AI advice or manual items."""
    merchant_id = merchant.id
    recommendation_ids = body.get("recommendation_ids") or []
    manual_items = body.get("items") or []
    if not isinstance(recommendation_ids, list) or not isinstance(manual_items, list):
        raise HTTPException(status_code=400, detail="recommendation_ids 和 items 必须是数组")
    # N10：显式提交空 items 且未指定建议 → 400 语义化报错。
    # 此前落入「加载今日建议」分支后报 404「未找到可用的采购建议」，
    # 把「客户端提交了空清单」误报成「资源不存在」。注意：不带 items 键
    # （如「一键生成今日清单」）仍走建议加载路径，未命中时保持原 404。
    raw_items = body.get("items")
    if isinstance(raw_items, list) and not raw_items and not recommendation_ids:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="采购清单不能为空",
        )
    if len(manual_items) > 100:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail="一次最多导入100个采购商品",
        )

    recs: list[Recommendation] = []
    should_load_advice = bool(recommendation_ids) or not manual_items
    if should_load_advice:
        today_start = utc_today_start()
        if recommendation_ids:
            try:
                parsed_ids = [uuid.UUID(str(rid)) for rid in recommendation_ids]
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="采购建议ID格式不正确") from exc
            rec_query = select(Recommendation).where(
                Recommendation.id.in_(parsed_ids),
                Recommendation.merchant_id == merchant_id,
            )
        else:
            rec_query = select(Recommendation).where(
                Recommendation.merchant_id == merchant_id,
                Recommendation.created_at >= today_start,
            )
        recs = list((await db.execute(rec_query)).scalars().all())

    if not recs and not manual_items:
        raise HTTPException(status_code=404, detail="未找到可用的采购建议")

    existing_query = select(PurchaseList).where(
        PurchaseList.merchant_id == merchant_id,
        PurchaseList.status.in_(["draft", "confirmed"]),
    )
    plist = (await db.execute(existing_query)).scalars().first()
    if not plist:
        plist = PurchaseList(merchant_id=merchant_id, status="draft")
        db.add(plist)
        await db.flush()

    rec_product_map = await _get_product_map(db, {r.product_id for r in recs})

    names = {
        str(item.get("name") or "").strip()
        for item in manual_items
        if isinstance(item, dict) and item.get("name")
    }
    manual_ids: set[int] = set()
    for item in manual_items:
        if not isinstance(item, dict) or item.get("product_id") in (None, ""):
            continue
        try:
            manual_ids.add(int(item["product_id"]))
        except (TypeError, ValueError):
            continue
    manual_products = (
        (
            await db.execute(
                select(ProductCategory).where(
                    (ProductCategory.id.in_(manual_ids)) | (ProductCategory.name.in_(names))
                )
            )
        )
        .scalars()
        .all()
        if manual_ids or names
        else []
    )
    manual_by_id = {product.id: product for product in manual_products}
    manual_by_name = {product.name: product for product in manual_products}
    # QA-05：商户自有 SKU（标准名 + 别名，带 merchant 过滤）优先于全局品类回退
    merchant_skus_by_name = await _load_merchant_skus_by_name(db, merchant_id, names)

    existing_items = (
        (
            await db.execute(
                select(PurchaseItem).where(
                    PurchaseItem.list_id == plist.id,
                    PurchaseItem.status != "cancelled",
                )
            )
        )
        .scalars()
        .all()
    )
    # QA-06：product_id → 现有采购项 的映射。重复录入同名/同商品时改为
    # 合并数量，不再「预填后 continue」静默丢弃。
    items_by_product: dict[int, PurchaseItem] = {item.product_id: item for item in existing_items}
    existing_product_ids = set(items_by_product)

    added_count = 0
    merged_count = 0
    matched_manual_count = 0
    unmatched_names: list[str] = []

    for rec in recs:
        product = rec_product_map.get(rec.product_id)
        qty = _to_d(rec.recommended_qty)
        if not product or qty <= 0 or rec.product_id in existing_product_ids:
            continue
        est_cost = _to_d(product.default_price)
        est_total = (qty * est_cost).quantize(Decimal("0.01"))
        rec_item = PurchaseItem(
            list_id=plist.id,
            merchant_id=merchant_id,
            recommendation_id=rec.id,
            product_id=rec.product_id,
            sku_id=rec.sku_id,
            recommended_qty=qty,
            actual_qty=qty,
            unit=product.unit,
            estimated_unit_cost=est_cost,
            estimated_cost=est_total,
            status="pending",
            reason=rec.suggestion,
        )
        db.add(rec_item)
        existing_product_ids.add(rec.product_id)
        items_by_product[rec.product_id] = rec_item
        added_count += 1

    for raw in manual_items:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        product = None
        if raw.get("product_id") not in (None, ""):
            try:
                product = manual_by_id.get(int(raw["product_id"]))
            except (TypeError, ValueError):
                product = None
        # QA-05：先按标准名/别名匹配商户自有 SKU，命中则找到/补建同名品类，
        # 采购项同时绑定 sku_id；品类逻辑保持为回退路径（向后兼容）。
        matched_sku = merchant_skus_by_name.get(name) if name else None
        if not product and name:
            product = manual_by_name.get(name)
        if not product and matched_sku is not None:
            product = await _ensure_category_for_sku(db, matched_sku)
        if not product:
            unmatched_names.append(name or "未命名商品")
            continue
        try:
            qty = _to_d(raw.get("qty", raw.get("quantity", 0)))
        except Exception:
            unmatched_names.append(name or product.name)
            continue
        if qty <= 0:
            unmatched_names.append(name or product.name)
            continue
        # QA 2026-10-03：数量上限校验（qty≤0 沿用上方既有 unmatched 语义）
        _validate_purchase_amounts(qty=qty)
        matched_manual_count += 1
        existing_item = items_by_product.get(product.id)
        if existing_item is not None and existing_item.status != "purchased":
            # QA-06：重复商品合并数量而非静默丢弃。
            # 单价语义：本次提交了新进价 → 整行按新进价重算（摊主最新意图）；
            # 未提交 → 沿用原行单价；合计同步重算，清单金额保持自洽。
            user_cost = _parse_user_cost(raw)
            # QA 2026-10-03：合并路径同样拦单价与合并后单项金额（先算后改，
            # 校验失败直接 422，session 未 commit 不落脏数据）。
            merged_qty = (existing_item.actual_qty or Decimal("0")) + qty
            line_cost = (
                user_cost
                if user_cost is not None
                else (
                    existing_item.actual_unit_cost
                    or existing_item.estimated_unit_cost
                    or _to_d(product.default_price)
                )
            )
            _validate_purchase_amounts(
                unit_cost=user_cost,
                line_total=(merged_qty * line_cost).quantize(Decimal("0.01")),
            )
            if user_cost is not None:
                existing_item.estimated_unit_cost = user_cost
                existing_item.actual_unit_cost = user_cost
            existing_item.recommended_qty = (existing_item.recommended_qty or Decimal("0")) + qty
            existing_item.actual_qty = merged_qty
            existing_item.estimated_cost = (existing_item.actual_qty * line_cost).quantize(
                Decimal("0.01")
            )
            if existing_item.actual_unit_cost is not None:
                existing_item.actual_cost = (
                    existing_item.actual_qty * existing_item.actual_unit_cost
                ).quantize(Decimal("0.01"))
            merged_count += 1
            continue
        if existing_item is not None:
            # QA-06：已入库（purchased）的历史项不合并，维持旧行为跳过
            continue
        # 优先采用用户手动录入的进价 cost（兼容 actual_unit_cost 字段），
        # 避免摊主输入的进价被丢弃导致后续毛利分析失真。
        default_cost = _to_d(product.default_price)
        user_cost = _parse_user_cost(raw)
        unit_cost = user_cost if user_cost is not None else default_cost
        item_total = (qty * unit_cost).quantize(Decimal("0.01"))
        # QA 2026-10-03：单价/单项金额上限（用户录入或品类默认价统一拦截，
        # cost=1e12 之类脏值不再落库）
        _validate_purchase_amounts(unit_cost=unit_cost, line_total=item_total)
        unit = str(raw.get("unit") or product.unit)[:20]
        source = str(raw.get("from") or raw.get("source") or "手工添加")[:100]
        manual_item = PurchaseItem(
            list_id=plist.id,
            merchant_id=merchant_id,
            product_id=product.id,
            # QA-05/QA-35：手动录入命中商户 SKU 时绑定 sku_id，批次/流水可溯源
            sku_id=matched_sku.id if matched_sku is not None else None,
            recommended_qty=qty,
            actual_qty=qty,
            unit=unit,
            estimated_unit_cost=unit_cost,
            estimated_cost=item_total,
            # 用户录入进价时同步写入实际单价/小计，保留原始成本数据
            actual_unit_cost=user_cost if user_cost is not None else None,
            actual_cost=item_total if user_cost is not None else None,
            status="pending",
            reason=source,
        )
        db.add(manual_item)
        items_by_product[product.id] = manual_item
        existing_product_ids.add(product.id)
        added_count += 1

    if manual_items and matched_manual_count == 0 and not recs:
        await db.rollback()
        names_text = "、".join(unmatched_names[:5])
        raise HTTPException(
            status_code=400, detail=f"商品目录中未找到：{names_text}，请先在商品目录添加"
        )

    await db.flush()
    active_items = (
        (
            await db.execute(
                select(PurchaseItem).where(
                    PurchaseItem.list_id == plist.id,
                    PurchaseItem.status != "cancelled",
                )
            )
        )
        .scalars()
        .all()
    )
    plist.item_count = len(active_items)
    plist.total_estimated_cost = sum(
        (_to_d(item.estimated_cost) for item in active_items), Decimal("0")
    ).quantize(Decimal("0.01"))
    await db.commit()

    # QA-06：合并信息如实回传，前端 toast 不再「假成功」
    merged_suffix = f"，合并{merged_count}项" if merged_count else ""
    return {
        "code": 0,
        "message": f"采购清单已更新，新增{added_count}项{merged_suffix}",
        "data": {
            "list_id": str(plist.id),
            "item_count": plist.item_count,
            "added_count": added_count,
            "merged_count": merged_count,
            "unmatched_items": unmatched_names,
        },
    }


# ---------------------------------------------------------------------------
# 今日清单
# ---------------------------------------------------------------------------


@router.get("/today", response_model=AnyResponse)
async def get_today_list(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Get today's active purchase list with all items."""
    merchant_id = merchant.id
    query = (
        select(PurchaseList)
        .where(
            PurchaseList.merchant_id == merchant_id,
            PurchaseList.status.in_(
                ["draft", "confirmed", "partial_arrival", "accepted", "stored"]
            ),
        )
        .order_by(PurchaseList.created_at.desc())
    )
    result = await db.execute(query)
    plist = result.scalars().first()

    if not plist:
        return {"code": 0, "data": None}

    items_query = (
        select(PurchaseItem)
        .where(PurchaseItem.list_id == plist.id)
        .order_by(PurchaseItem.created_at.asc())
    )
    items_result = await db.execute(items_query)
    items = items_result.scalars().all()

    product_ids = {i.product_id for i in items}
    product_names = {}
    if product_ids:
        prod_query = select(ProductCategory).where(ProductCategory.id.in_(product_ids))
        prod_result = await db.execute(prod_query)
        for p in prod_result.scalars().all():
            product_names[p.id] = p.name

    return {
        "code": 0,
        "data": {
            "list_id": str(plist.id),
            "order_no": _gen_order_no(plist),
            "status": plist.status,
            "payment_status": plist.payment_status,
            "paid_amount": float(plist.paid_amount),
            "total_estimated_cost": float(plist.total_estimated_cost)
            if plist.total_estimated_cost
            else 0,
            "total_actual_cost": float(plist.total_actual_cost)
            if plist.total_actual_cost
            else None,
            "item_count": plist.item_count,
            "created_at": plist.created_at.isoformat() if plist.created_at else None,
            "confirmed_at": plist.confirmed_at.isoformat() if plist.confirmed_at else None,
            "accepted_at": plist.accepted_at.isoformat() if plist.accepted_at else None,
            "expected_arrival_date": plist.expected_arrival_date.isoformat()
            if plist.expected_arrival_date
            else None,
            "items": [
                {
                    "item_id": str(item.id),
                    "product_id": item.product_id,
                    "product_name": product_names.get(item.product_id, f"商品{item.product_id}"),
                    "recommended_qty": float(item.recommended_qty)
                    if item.recommended_qty
                    else None,
                    "actual_qty": float(item.actual_qty),
                    "unit": item.unit,
                    "estimated_unit_cost": float(item.estimated_unit_cost)
                    if item.estimated_unit_cost
                    else None,
                    "actual_unit_cost": float(item.actual_unit_cost)
                    if item.actual_unit_cost
                    else None,
                    "estimated_cost": float(item.estimated_cost) if item.estimated_cost else None,
                    "actual_cost": float(item.actual_cost) if item.actual_cost else None,
                    "status": item.status,
                    "reason": item.reason,
                    # 验收字段
                    "arrival_qty": float(item.arrival_qty) if item.arrival_qty else None,
                    "accepted_qty": float(item.accepted_qty) if item.accepted_qty else None,
                    "shortage_qty": float(item.shortage_qty) if item.shortage_qty else None,
                    "damaged_qty": float(item.damaged_qty) if item.damaged_qty else None,
                    "rejected_qty": float(item.rejected_qty) if item.rejected_qty else None,
                    "returned_qty": float(item.returned_qty) if item.returned_qty else None,
                    "package_count": item.package_count,
                    "net_weight": float(item.net_weight) if item.net_weight else None,
                    "quality_ok": item.quality_ok,
                    "acceptance_notes": item.acceptance_notes,
                }
                for item in items
            ],
        },
    }


# ---------------------------------------------------------------------------
# 采购历史
# ---------------------------------------------------------------------------


@router.get("/history", response_model=AnyResponse)
async def get_purchase_history(
    status: str | None = None,
    days: int = 30,
    page: int = 1,
    limit: int = 20,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """List historical purchase lists with optional status filter and pagination."""
    from datetime import timedelta

    from sqlalchemy import func

    merchant_id = merchant.id

    # P1-1 统一分页防护：本端点此前对 page/limit 完全不设防——limit=-1 在
    # SQLite 等于无上限返回全表，page=0 在 PostgreSQL 上算出负 OFFSET 直接
    # 500。现与 voice/pos 同款：page<1 归 1，limit≤0 → 空列表（RA-12 语义），
    # 超 100 截断。pages 计算依赖 limit>0，故 limit≤0 必须先短路。
    page = sanitize_page(page)
    limit = sanitize_limit(limit)
    if limit <= 0:
        return {
            "code": 0,
            "data": [],
            "pagination": {"page": page, "limit": 0, "total": 0, "pages": 0},
        }

    base_filters = [PurchaseList.merchant_id == merchant_id]

    if status:
        base_filters.append(PurchaseList.status == status)
    else:
        base_filters.append(
            PurchaseList.status.in_(["stored", "completed", "cancelled", "returned"])
        )

    if days and days > 0:
        cutoff = utc_now() - timedelta(days=days)
        base_filters.append(PurchaseList.created_at >= cutoff)

    # Count total
    count_query = select(func.count()).select_from(PurchaseList).where(*base_filters)
    total = (await db.execute(count_query)).scalar() or 0

    # Fetch page
    query = select(PurchaseList).where(*base_filters).order_by(PurchaseList.created_at.desc())
    offset_val = (page - 1) * limit
    query = query.offset(offset_val).limit(limit)
    lists = (await db.execute(query)).scalars().all()

    # Batch load item counts
    list_ids = [purchase_list.id for purchase_list in lists]
    item_counts: dict = {}
    if list_ids:
        count_items_q = (
            select(PurchaseItem.list_id, func.count(PurchaseItem.id))
            .where(PurchaseItem.list_id.in_(list_ids))
            .group_by(PurchaseItem.list_id)
        )
        for row in (await db.execute(count_items_q)).all():
            item_counts[row[0]] = row[1]

    return {
        "code": 0,
        "data": [
            {
                "list_id": str(purchase_list.id),
                "order_no": _gen_order_no(purchase_list),
                "status": purchase_list.status,
                "payment_status": purchase_list.payment_status,
                "item_count": purchase_list.item_count or item_counts.get(purchase_list.id, 0),
                "total_estimated_cost": float(purchase_list.total_estimated_cost)
                if purchase_list.total_estimated_cost
                else 0,
                "total_actual_cost": float(purchase_list.total_actual_cost)
                if purchase_list.total_actual_cost
                else None,
                "paid_amount": float(purchase_list.paid_amount) if purchase_list.paid_amount else 0,
                "created_at": purchase_list.created_at.isoformat()
                if purchase_list.created_at
                else None,
                "stored_at": purchase_list.stored_at.isoformat()
                if purchase_list.stored_at
                else None,
            }
            for purchase_list in lists
        ],
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "pages": (total + limit - 1) // limit,
        },
    }


# ---------------------------------------------------------------------------
# 确认采购单 (draft → confirmed)
# ---------------------------------------------------------------------------


@router.post("/{list_id}/confirm-order", response_model=AnyResponse)
async def confirm_purchase_order(
    list_id: uuid.UUID,
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权下单/验收/退货）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Formal confirm: draft → confirmed. Sets expected_arrival_date from supplier lead_time."""
    # BUG-04：日结锁 —— 当日已日结（closed）则 409，防止关账后改写该业务日。
    # 必须在一切行锁之前（锁序约束见 settlement_guard 模块头）。
    await ensure_settlement_open(db, merchant.id)
    plist = await db.scalar(select(PurchaseList).where(PurchaseList.id == list_id))
    if not plist or plist.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="采购清单不存在")
    if plist.status != "draft":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"只有草稿状态可确认，当前: {plist.status}",
        )

    # Calculate expected arrival date from supplier lead_time_hours
    lead_hours = 24  # default
    items = (
        (
            await db.execute(
                select(PurchaseItem).where(
                    PurchaseItem.list_id == list_id,
                    PurchaseItem.status != "cancelled",
                )
            )
        )
        .scalars()
        .all()
    )

    # Find the shortest lead time among assigned suppliers
    supplier_ids = {i.supplier_id for i in items if i.supplier_id}
    if supplier_ids:
        suppliers = (
            (await db.execute(select(Supplier).where(Supplier.id.in_(supplier_ids))))
            .scalars()
            .all()
        )
        leads = [
            s.lead_time_hours for s in suppliers if s.lead_time_hours and s.lead_time_hours > 0
        ]
        if leads:
            lead_hours = min(leads)

    from datetime import timedelta

    _set_status(plist, "confirmed")
    plist.confirmed_at = utc_now()
    plist.expected_arrival_date = utc_now() + timedelta(hours=lead_hours)

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="purchase_confirm_order",
            target_table="purchase_lists",
            target_id=str(plist.id),
            after_data={"status": "confirmed", "lead_hours": lead_hours},
            reason=body.get("notes", "确认采购单"),
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": "采购单已确认",
        "data": {
            "list_id": str(plist.id),
            "status": "confirmed",
            "expected_arrival_date": plist.expected_arrival_date.isoformat()
            if plist.expected_arrival_date
            else None,
        },
    }


# ---------------------------------------------------------------------------
# 编辑 / 取消采购项
# ---------------------------------------------------------------------------


@router.put("/item/{item_id}", response_model=AnyResponse)
async def update_purchase_item(
    item_id: uuid.UUID,
    body: PurchaseItemUpdateRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权下单/验收/退货）
    _perm=Depends(require_permission("purchase_confirm")),
):
    query = select(PurchaseItem).where(
        PurchaseItem.id == item_id,
        PurchaseItem.merchant_id == merchant.id,
    )
    result = await db.execute(query)
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="采购项不存在或无权访问")
    if item.status == "purchased":
        raise HTTPException(status_code=400, detail="已采购的项目不能修改")

    # QA 2026-10-03：与 from-advice 同款数量/金额上限校验（共用
    # _validate_purchase_amounts，在改行前校验，失败不落脏数据）。
    # qty>0 不在此拦 —— 请求模型已限 ge=0，0 值修正场景允许；只拦上限。
    eff_qty = Decimal(str(body.actual_qty)) if body.actual_qty is not None else item.actual_qty
    eff_unit_cost = (
        Decimal(str(body.actual_unit_cost))
        if body.actual_unit_cost is not None
        else item.actual_unit_cost
    )
    line_total = (
        (eff_qty * eff_unit_cost).quantize(Decimal("0.01"))
        if eff_qty is not None and eff_unit_cost is not None
        else None
    )
    _validate_purchase_amounts(qty=eff_qty, unit_cost=eff_unit_cost, line_total=line_total)

    if body.actual_qty is not None:
        item.actual_qty = Decimal(str(body.actual_qty))
    if body.actual_unit_cost is not None:
        item.actual_unit_cost = Decimal(str(body.actual_unit_cost))
        item.actual_cost = (item.actual_qty * item.actual_unit_cost).quantize(Decimal("0.01"))
    elif item.actual_unit_cost:
        item.actual_cost = (item.actual_qty * item.actual_unit_cost).quantize(Decimal("0.01"))
    if body.supplier_id is not None:
        # MOD-28：供应商归属/存在性校验——原实现直接赋值，任意 UUID → 外键违约
        # 500；其他商户的 supplier_id → 外键通过、跨租户数据链接写入本商户
        # 采购项，应付/对账/按供应商聚合全被污染（与 add_supplier_product 的
        # 双重归属校验口径对齐）。
        supplier = await db.scalar(
            select(Supplier).where(
                Supplier.id == body.supplier_id,
                Supplier.merchant_id == merchant.id,
            )
        )
        if not supplier:
            raise HTTPException(status_code=404, detail="供应商不存在或无权访问")
        item.supplier_id = supplier.id

    if item.recommended_qty and item.recommended_qty > 0:
        item.deviation_ratio = round(
            (item.actual_qty - item.recommended_qty) / item.recommended_qty * Decimal("100"), 1
        )

    await db.commit()
    return {
        "code": 0,
        "message": "采购项已更新",
        "data": {
            "item_id": str(item.id),
            "actual_qty": float(item.actual_qty),
            "actual_cost": float(item.actual_cost) if item.actual_cost else None,
            "deviation_ratio": float(item.deviation_ratio) if item.deviation_ratio else None,
        },
    }


@router.delete("/item/{item_id}", response_model=AnyResponse)
async def cancel_purchase_item(
    item_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权下单/验收/退货）
    _perm=Depends(require_permission("purchase_confirm")),
):
    query = select(PurchaseItem).where(
        PurchaseItem.id == item_id,
        PurchaseItem.merchant_id == merchant.id,
    )
    result = await db.execute(query)
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="采购项不存在或无权访问")
    if item.status == "purchased":
        raise HTTPException(status_code=400, detail="已采购的项目不能取消")

    item.status = "cancelled"
    await db.commit()
    return {"code": 0, "message": "采购项已取消"}


# ---------------------------------------------------------------------------
# 到货验收（阶段A 核心新增）
# ---------------------------------------------------------------------------


@router.post("/{list_id}/acceptance", response_model=AnyResponse)
async def record_acceptance(
    list_id: uuid.UUID,
    body: RecordAcceptanceRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Record arrival acceptance for purchase items.

    Saves package count, weights, quality check, shortage/damage/reject data.
    Does NOT create inventory — call /acceptance/confirm for that.
    """
    # BUG-04：日结锁 —— 当日已日结（closed）则 409（锁序约束见 settlement_guard）。
    await ensure_settlement_open(db, merchant.id)
    list_query = select(PurchaseList).where(PurchaseList.id == list_id)
    list_result = await db.execute(list_query)
    plist = list_result.scalar_one_or_none()
    if plist is None or plist.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="采购清单不存在")
    # X13（2026-10-04）：状态机前置校验 —— draft 直接验收会跳过「确认下单」
    # 步骤，且跳步后 confirm-order 永久 409（只有 draft 可确认），清单卡死在
    # 无 confirmed_at 的 accepted 态。按 VALID_TRANSITIONS["draft"]（仅
    # confirmed/cancelled 合法）在此拦截，强制走 draft → confirm-order →
    # acceptance 正规顺序；confirmed/partial_arrival/accepted 的既有合法
    # 验收路径不受影响。
    if plist.status == "draft":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="请先确认采购单再登记到货",
        )
    if plist.status not in ("confirmed", "partial_arrival", "accepted"):
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"当前状态({plist.status})不支持验收",
        )

    items_query = select(PurchaseItem).where(PurchaseItem.list_id == list_id)
    all_items = (await db.execute(items_query)).scalars().all()
    item_map = {item.id: item for item in all_items}

    # QA 二轮 N5（2026-10-03）：验收数量/实际单价/单项总额三重上限 —— 与
    # from-advice / PUT /item 同口径（复用 _validate_purchase_amounts），在改行
    # 前整批预检，任一项超限直接 422（文案同源），不落部分脏数据。
    # accepted_qty=0 是合法缺货场景（schema ge=0 放行、confirm 侧 qty<=0 跳过
    # 入库），只拦上限不拦零值；未传 actual_unit_cost 时不校单价/总额（confirm
    # 会回退 estimated_unit_cost，该值已在 from-advice / PUT /item 受同上限约束）。
    # /acceptance/confirm 不接受成本入参（ConfirmAcceptanceRequest 仅 notes），
    # 无需重复校验。
    for spec in body.items:
        target = item_map.get(spec.item_id)
        if target is None or target.status == "cancelled":
            # 不存在的项由下方主循环 404；已取消项主循环 continue（其入参不
            # 生效），预校验同样跳过，避免无效行的脏值拦住整单合法验收。
            continue
        accepted_qty = Decimal(str(spec.accepted_qty))
        unit_cost = (
            Decimal(str(spec.actual_unit_cost)) if spec.actual_unit_cost is not None else None
        )
        line_total = (
            (accepted_qty * unit_cost).quantize(Decimal("0.01")) if unit_cost is not None else None
        )
        _validate_purchase_amounts(qty=accepted_qty, unit_cost=unit_cost, line_total=line_total)

    total_accepted = Decimal("0")
    total_shortage = Decimal("0")
    total_damaged = Decimal("0")
    total_rejected = Decimal("0")
    processed = 0

    for spec in body.items:
        item = item_map.get(spec.item_id)
        if not item:
            raise HTTPException(status_code=404, detail=f"采购项 {spec.item_id} 不存在")
        if item.status == "cancelled":
            continue

        # Save acceptance data
        item.arrival_qty = Decimal(str(spec.arrival_qty))
        item.accepted_qty = Decimal(str(spec.accepted_qty))
        item.shortage_qty = Decimal(str(spec.shortage_qty))
        item.damaged_qty = Decimal(str(spec.damaged_qty))
        item.rejected_qty = Decimal(str(spec.rejected_qty))
        item.returned_qty = Decimal(str(spec.returned_qty))
        item.replenish_qty = Decimal(str(spec.replenish_qty))
        item.package_count = spec.package_count
        if spec.gross_weight is not None:
            item.gross_weight = Decimal(str(spec.gross_weight))
        if spec.tare_weight is not None:
            item.tare_weight = Decimal(str(spec.tare_weight))
        if spec.net_weight is not None:
            item.net_weight = Decimal(str(spec.net_weight))
        if spec.actual_unit_cost is not None:
            item.actual_unit_cost = Decimal(str(spec.actual_unit_cost))
            item.actual_cost = (item.accepted_qty * item.actual_unit_cost).quantize(Decimal("0.01"))
        item.quality_ok = spec.quality_ok
        item.acceptance_photos = spec.acceptance_photos
        item.certificates = spec.certificates
        item.acceptance_notes = spec.acceptance_notes
        item.accepted_at = utc_now()

        total_accepted += item.accepted_qty or Decimal("0")
        total_shortage += item.shortage_qty or Decimal("0")
        total_damaged += item.damaged_qty or Decimal("0")
        total_rejected += item.rejected_qty or Decimal("0")
        processed += 1

    # Transition: confirmed/partial_arrival → accepted（B-05 接线状态机并解开
    # partial_arrival 验收后卡死、永远进不了 /acceptance/confirm 的死角；
    # draft 已被上方 X13 守卫拦截，不再出现在允许集合里）。
    if plist.status in ("confirmed", "partial_arrival"):
        _set_status(plist, "accepted")
    plist.accepted_at = utc_now()
    if body.notes:
        plist.notes = (plist.notes or "") + "\n验收: " + body.notes

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="purchase_acceptance",
            target_table="purchase_lists",
            target_id=str(plist.id),
            after_data={
                "items_processed": processed,
                "total_accepted": float(total_accepted),
                "total_shortage": float(total_shortage),
                "total_damaged": float(total_damaged),
                "total_rejected": float(total_rejected),
            },
            reason=body.notes or "到货验收",
            operator="merchant",
        )
    )

    await db.commit()

    return {
        "code": 0,
        "message": f"验收完成，{processed}项",
        "data": {
            "list_id": str(plist.id),
            "status": plist.status,
            "items_processed": processed,
            "total_accepted_qty": float(total_accepted),
            "total_shortage": float(total_shortage),
            "total_damaged": float(total_damaged),
            "total_rejected": float(total_rejected),
        },
    }


@router.post("/{list_id}/acceptance/confirm", response_model=AnyResponse)
async def confirm_acceptance(
    list_id: uuid.UUID,
    body: ConfirmAcceptanceRequest = ConfirmAcceptanceRequest(),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Confirm acceptance → create batches, inventory records, and supplier payables.

    Only accepted quantities are entered into inventory.
    Idempotent: items with inventory_record_id are skipped.
    State must be 'accepted'.
    """
    # BUG-04：日结锁 —— 入库写批次/库存/应付，当日已日结（closed）则 409。
    # 必须在 PurchaseList 行锁之前（锁序约束见 settlement_guard 模块头）。
    await ensure_settlement_open(db, merchant.id)
    # 行锁串行化整个多步入库（批次/库存/应付），防并发双 confirm 双重入库
    # （SQLite 忽略 FOR UPDATE 属预期，靠状态检查 + 幂等键兜底；PG16 生效）。
    list_query = select(PurchaseList).where(PurchaseList.id == list_id).with_for_update()
    list_result = await db.execute(list_query)
    plist = list_result.scalar_one_or_none()
    if plist is None or plist.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="采购清单不存在")
    if plist.status != "accepted":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"必须先完成验收才能入库，当前状态: {plist.status}",
        )

    all_items_query = select(PurchaseItem).where(
        PurchaseItem.list_id == list_id,
        PurchaseItem.status != "cancelled",
    )
    all_items = (await db.execute(all_items_query)).scalars().all()
    if not all_items:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="采购清单为空",
        )

    items = [i for i in all_items if not i.inventory_record_id]
    product_ids = {i.product_id for i in items}
    product_map = await _get_product_map(db, product_ids)

    total_actual_cost = Decimal("0")
    confirmed_count = 0
    created_records = []
    now = utc_now()

    for item in items:
        if item.inventory_record_id:
            continue

        product = product_map.get(item.product_id)
        product_name = product.name if product else f"商品{item.product_id}"
        # QA-35：优先用采购项上已绑定的商户 SKU（QA-05 手动录入路径会写入），
        # 避免批次/流水溯源只到品类粒度；未绑定时按品类名回退解析。
        sku_id = item.sku_id or await resolve_sku_id(
            db, plist.merchant_id, product_id=item.product_id
        )

        # Use accepted_qty if available, otherwise actual_qty (for backward compat)
        qty_to_store = item.accepted_qty if item.accepted_qty is not None else item.actual_qty
        if qty_to_store <= 0:
            continue

        unit_cost = item.actual_unit_cost or item.estimated_unit_cost
        actual_cost = (qty_to_store * (unit_cost or Decimal("0"))).quantize(Decimal("0.01"))

        batch_label = f"{product_name}-{now.strftime('%m%d%H%M%S')}"
        record = InventoryRecord(
            merchant_id=plist.merchant_id,
            product_id=item.product_id,
            sku_id=sku_id,
            quantity=abs(qty_to_store),
            unit=item.unit,
            unit_cost=unit_cost,
            total_amount=actual_cost,
            event_type="purchase",
            event_time=now,
            source="purchase_list",
            batch_label=batch_label,
            notes=f"验收入库: 到货{_fmt_q(item.arrival_qty)} 合格{_fmt_q(item.accepted_qty)}",
            idempotency_key=_purchase_inventory_idem_key(plist.id, item.id),
        )
        db.add(record)
        await db.flush()

        await create_batch(
            db,
            merchant_id=plist.merchant_id,
            product_id=item.product_id,
            product_name=product_name,
            batch_label=batch_label,
            quantity=abs(qty_to_store),
            sku_id=sku_id,
            unit_cost=item.actual_unit_cost or item.estimated_unit_cost,
        )

        item.inventory_record_id = record.id
        item.status = "purchased"
        item.purchased_at = now

        # Generate supplier payable
        # 应付幂等键：源串 88 字符超 supplier_payables.idempotency_key VARCHAR(64)，
        # 压缩后 legacy /confirm 与 /acceptance/confirm 共用同一键空间互相兜底
        idem_key = short_idem_key("purchase-payable", plist.id, item.id)
        await record_supplier_payable_from_purchase(db, plist, item, idempotency_key=idem_key)

        if item.recommendation_id:
            rec = await db.get(Recommendation, item.recommendation_id)
            if rec:
                rec.was_adopted = True
                rec.actual_deviation = (
                    Decimal(str(item.deviation_ratio)) if item.deviation_ratio else Decimal("0")
                )

        total_actual_cost += actual_cost
        confirmed_count += 1
        created_records.append(
            {
                "item_id": str(item.id),
                "product_id": item.product_id,
                "product_name": product_name,
                "qty": float(qty_to_store),
                "unit_cost": float(unit_cost) if unit_cost else None,
                "record_id": str(record.id),
            }
        )

    _set_status(plist, "stored")
    plist.total_actual_cost = total_actual_cost.quantize(Decimal("0.01"))
    plist.stored_at = now

    db.add(
        AuditLog(
            merchant_id=plist.merchant_id,
            action="purchase_accept_confirm",
            target_table="purchase_lists",
            target_id=str(plist.id),
            after_data={"confirmed_count": confirmed_count, "total_cost": float(total_actual_cost)},
            reason=body.notes or "确认验收入库",
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": f"验收确认完成，共入库{confirmed_count}项",
        "data": {
            "list_id": str(plist.id),
            "status": plist.status,
            "confirmed_count": confirmed_count,
            "total_actual_cost": float(total_actual_cost),
            "records": created_records,
        },
    }


# ---------------------------------------------------------------------------
# 供应商付款
# ---------------------------------------------------------------------------


@router.post("/supplier-payment", response_model=AnyResponse)
async def pay_supplier(
    body: SupplierPaymentRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("supplier_payment")),
):
    """Record a payment to a supplier."""
    # BUG-04：日结锁 —— 付款写 SupplierPayable，当日已日结（closed）则 409。
    await ensure_settlement_open(db, merchant.id)
    supplier = await db.get(Supplier, body.supplier_id)
    if not supplier or supplier.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="供应商不存在")

    try:
        payment = await record_supplier_payment(
            db,
            merchant_id=merchant.id,
            supplier_id=body.supplier_id,
            payable_ids=body.payable_ids,
            amount=Decimal(str(body.amount)),
            note=body.note or f"{body.method}付款",
            idempotency_key=body.idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="supplier_payment",
            target_table="supplier_payables",
            target_id=str(payment.id),
            after_data={
                "supplier_id": str(body.supplier_id),
                "amount": float(body.amount),
                "method": body.method,
            },
            reason=body.note,
            operator="merchant",
        )
    )
    await db.commit()

    new_balance = await get_supplier_balance(db, merchant.id, body.supplier_id)

    # Auto-complete: if all purchase lists for this supplier are fully paid, mark them completed
    if new_balance <= 0:
        # Find stored lists for this supplier that are fully paid.
        # 修复：原查询缺供应商维度，会把本商户其他供应商的 stored+paid 清单
        # 一并误标 completed。PurchaseList 无 supplier_id，经条目反查该供应商的清单。
        stored_lists = (
            (
                await db.execute(
                    select(PurchaseList).where(
                        PurchaseList.merchant_id == merchant.id,
                        PurchaseList.status == "stored",
                        PurchaseList.id.in_(
                            select(PurchaseItem.list_id).where(
                                PurchaseItem.merchant_id == merchant.id,
                                PurchaseItem.supplier_id == body.supplier_id,
                            )
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for pl in stored_lists:
            if pl.payment_status == "paid":
                _set_status(pl, "completed")
                pl.completed_at = utc_now()

    await db.commit()

    return {
        "code": 0,
        "message": f"已向供应商付款 ¥{body.amount}",
        "data": {
            "payment_id": str(payment.id),
            "supplier_id": str(body.supplier_id),
            "amount": body.amount,
            "method": body.method,
            "new_balance": float(new_balance),
        },
    }


# ---------------------------------------------------------------------------
# 采购退货
# ---------------------------------------------------------------------------


@router.post("/items/{item_id}/return", response_model=AnyResponse)
async def return_purchase_item(
    item_id: uuid.UUID,
    body: PurchaseReturnRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Return purchased goods to supplier, optionally offset payable."""
    # BUG-04：日结锁 —— 退货冲减批次/应付，当日已日结（closed）则 409。
    # 必须在 PurchaseItem 行锁之前（锁序约束见 settlement_guard 模块头）。
    await ensure_settlement_open(db, merchant.id)
    item = await db.scalar(
        select(PurchaseItem)
        .where(
            PurchaseItem.id == item_id,
            PurchaseItem.merchant_id == merchant.id,
        )
        .with_for_update()
    )
    if not item:
        raise HTTPException(status_code=404, detail="采购项不存在")
    if item.status != "purchased":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"只能退已采购的项目，当前状态: {item.status}",
        )

    return_qty = Decimal(str(body.return_qty))
    available = (item.accepted_qty or item.actual_qty) - (item.returned_qty or Decimal("0"))
    if return_qty > available:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.QUANTITY_INVALID,
            detail=f"退货量{return_qty}超过可退量{available}",
        )

    unit_cost = item.actual_unit_cost or item.estimated_unit_cost or Decimal("0")
    return_amount = (return_qty * unit_cost).quantize(Decimal("0.01"))

    # F1: idempotency keys include the accumulated returned_qty (BEFORE this
    # return) so multiple returns on the same item never collide on the unique
    # constraint. item.returned_qty is updated below after the records are
    # created, so reading it here yields the pre-update value.
    prior_returned = item.returned_qty or Decimal("0")

    # Reverse inventory
    db.add(
        InventoryRecord(
            merchant_id=merchant.id,
            product_id=item.product_id,
            sku_id=item.sku_id,
            quantity=-return_qty,  # negative = stock decrease
            unit=item.unit,
            unit_cost=unit_cost,
            total_amount=return_amount,
            event_type="purchase_return",
            event_time=utc_now(),
            source="purchase_list",
            notes=f"退货给供应商: {body.reason}",
            idempotency_key=short_idem_key("purchase-return", item.id, prior_returned, return_qty),
        )
    )

    # 批次同步缩减（V2-H4）：修复前只减账面不减批次 → 批次仍按旧余量参与
    # FIFO 消耗，造成超卖。按 rollback purchase 分支口径同步压降
    # remaining_qty / purchase_qty（详见 services/batch.py 注释），
    # 优先按本采购项入库时的 batch_label 精确命中。
    purchase_record = (
        await db.get(InventoryRecord, item.inventory_record_id)
        if item.inventory_record_id
        else None
    )
    await reduce_batches_on_purchase_return(
        db,
        merchant.id,
        item.product_id,
        return_qty,
        batch_label=purchase_record.batch_label if purchase_record else None,
        sku_id=item.sku_id,
    )

    # F2: Offset payable — reconcile the original purchase-direction SupplierPayable
    # instead of inserting a bare payment row that leaves settled_amount stale.
    if body.offset_payable and item.supplier_id and return_amount > 0:
        # Find purchase-direction payables for this supplier + list that still
        # carry an outstanding balance.
        purchase_payables = (
            (
                await db.execute(
                    select(SupplierPayable)
                    .where(
                        SupplierPayable.merchant_id == merchant.id,
                        SupplierPayable.supplier_id == item.supplier_id,
                        SupplierPayable.purchase_list_id == item.list_id,
                        SupplierPayable.direction == "purchase",
                    )
                    .order_by(SupplierPayable.created_at, SupplierPayable.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        payable_ids = [
            p.id for p in purchase_payables if (p.amount - (p.settled_amount or Decimal("0"))) > 0
        ]

        if payable_ids:
            # Reuse the payment reconciliation logic — it creates the payment
            # row, increases settled_amount on the purchase rows, and syncs the
            # PurchaseList payment status. This keeps supplier_balance and
            # remaining_total consistent.
            await record_supplier_payment(
                db,
                merchant_id=merchant.id,
                supplier_id=item.supplier_id,
                payable_ids=payable_ids,
                amount=return_amount,
                note=f"退货抵扣: {body.reason}",
                idempotency_key=short_idem_key("purchase-return-payable", item.id, prior_returned),
            )
        else:
            # No outstanding purchase payable to offset (e.g. already fully paid
            # or item has no linked payable) — record a standalone payment so the
            # supplier balance still reflects the refund.
            db.add(
                SupplierPayable(
                    merchant_id=merchant.id,
                    supplier_id=item.supplier_id,
                    direction="payment",
                    amount=return_amount,
                    purchase_list_id=item.list_id,
                    note=f"退货抵扣: {body.reason}",
                    settled=True,
                    idempotency_key=short_idem_key(
                        "purchase-return-payable", item.id, prior_returned
                    ),
                )
            )

    item.returned_qty = (item.returned_qty or Decimal("0")) + return_qty
    remaining = (item.accepted_qty or item.actual_qty) - (item.returned_qty or Decimal("0"))
    if remaining <= 0:
        item.status = "returned"

    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="purchase_return",
            target_table="purchase_items",
            target_id=str(item.id),
            after_data={
                "return_qty": float(return_qty),
                "reason": body.reason,
                "return_amount": float(return_amount),
                "offset_payable": body.offset_payable,
            },
            reason=body.reason,
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": f"已退货 {float(return_qty)}{item.unit}，抵扣 ¥{float(return_amount)}",
        "data": {
            "item_id": str(item.id),
            "return_qty": float(return_qty),
            "reason": body.reason,
            "offset_payable": body.offset_payable,
            "new_item_status": item.status,
        },
    }


# ---------------------------------------------------------------------------
# Legacy: 直接确认采购（跳过验收，兼容旧流程）
# ---------------------------------------------------------------------------


@router.post("/{list_id}/confirm", response_model=AnyResponse)
async def confirm_purchase(
    list_id: uuid.UUID,
    body: dict = Body(default={}),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12①：采购写端点统一挂 purchase_confirm（cashier 无此权限，防越权）
    _perm=Depends(require_permission("purchase_confirm")),
):
    """Legacy direct confirmation.

    New integrations should use /acceptance followed by /acceptance/confirm.
    """
    # BUG-04：日结锁 —— 入库写批次/库存/应付，当日已日结（closed）则 409。
    # 必须在 PurchaseList 行锁之前（锁序约束见 settlement_guard 模块头）。
    await ensure_settlement_open(db, merchant.id)
    # 行锁 + 已入库状态检查：防并发双 confirm 双重入库，以及重复 confirm
    # 把 total_actual_cost 清零、重复写审计日志的旧缺陷。
    list_query = select(PurchaseList).where(PurchaseList.id == list_id).with_for_update()
    list_result = await db.execute(list_query)
    plist = list_result.scalar_one_or_none()
    if plist is None or plist.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="采购清单不存在")
    # B-06：与 record_acceptance 同口径收紧。旧守卫只排除 stored/completed，
    # 导致 draft 跳步（跳过「确认下单」、无 confirmed_at 直接入库）、
    # cancelled/returned 终态被复活并产生库存与应付账款（账实风险）。
    # 仅 confirmed/accepted/partial_arrival 允许走 legacy 直接入库链。
    if plist.status not in ("confirmed", "accepted", "partial_arrival"):
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"当前状态({plist.status})不允许直接确认入库，请先确认下单并完成验收",
        )

    all_items_query = select(PurchaseItem).where(PurchaseItem.list_id == list_id)
    all_items = (await db.execute(all_items_query)).scalars().all()
    if not all_items:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="采购清单为空，无可确认项目",
        )

    items = [i for i in all_items if i.status == "pending" and not i.inventory_record_id]
    product_ids = {i.product_id for i in items}
    product_map = await _get_product_map(db, product_ids)

    total_actual_cost = Decimal("0")
    confirmed_count = 0
    created_records = []
    now = utc_now()

    for item in items:
        if item.inventory_record_id:
            continue

        product = product_map.get(item.product_id)
        product_name = product.name if product else f"商品{item.product_id}"
        # QA-35：同 confirm_acceptance —— 采购项已绑定的商户 SKU 优先
        sku_id = item.sku_id or await resolve_sku_id(
            db, plist.merchant_id, product_id=item.product_id
        )

        batch_label = f"{product_name}-{now.strftime('%m%d%H%M%S')}"
        record = InventoryRecord(
            merchant_id=plist.merchant_id,
            product_id=item.product_id,
            sku_id=sku_id,
            quantity=abs(item.actual_qty),
            unit=item.unit,
            unit_cost=item.actual_unit_cost or item.estimated_unit_cost,
            total_amount=item.actual_cost or item.estimated_cost,
            event_type="purchase",
            event_time=now,
            source="purchase_list",
            batch_label=batch_label,
            idempotency_key=_purchase_inventory_idem_key(plist.id, item.id),
        )
        db.add(record)
        await db.flush()

        await create_batch(
            db,
            merchant_id=plist.merchant_id,
            product_id=item.product_id,
            product_name=product_name,
            batch_label=batch_label,
            quantity=abs(item.actual_qty),
            sku_id=sku_id,
            unit_cost=item.actual_unit_cost or item.estimated_unit_cost,
        )

        item.inventory_record_id = record.id
        item.status = "purchased"
        item.purchased_at = now

        idem_key = short_idem_key("purchase-payable", plist.id, item.id)
        await record_supplier_payable_from_purchase(db, plist, item, idempotency_key=idem_key)

        if item.recommendation_id:
            rec = await db.get(Recommendation, item.recommendation_id)
            if rec:
                rec.was_adopted = True
                rec.actual_deviation = (
                    Decimal(str(item.deviation_ratio)) if item.deviation_ratio else Decimal("0")
                )

        total_actual_cost += item.actual_cost or item.estimated_cost or Decimal("0")
        confirmed_count += 1
        created_records.append(
            {
                "item_id": str(item.id),
                "product_id": item.product_id,
                "product_name": product_name,
                "qty": float(item.actual_qty),
                "record_id": str(record.id),
            }
        )

    plist.status = "stored"
    plist.total_actual_cost = total_actual_cost.quantize(Decimal("0.01"))
    plist.stored_at = now

    db.add(
        AuditLog(
            merchant_id=plist.merchant_id,
            action="purchase_confirm",
            target_table="purchase_lists",
            target_id=str(plist.id),
            after_data={"confirmed_count": confirmed_count, "total_cost": float(total_actual_cost)},
            reason=body.get("notes", "批量确认采购"),
            operator="merchant",
        )
    )
    await db.commit()

    return {
        "code": 0,
        "message": f"采购完成，共入库{confirmed_count}项",
        "data": {
            "list_id": str(plist.id),
            "status": plist.status,
            "confirmed_count": confirmed_count,
            "total_actual_cost": float(total_actual_cost),
            "records": created_records,
        },
    }


class PurchaseTransitionRequest(BaseModel):
    target: Literal["partial_arrival", "returned", "cancelled"]
    reason: str | None = Field(default=None, max_length=500)


@router.post("/{list_id}/transition", response_model=AnyResponse)
async def transition_purchase_list(
    list_id: uuid.UUID,
    body: PurchaseTransitionRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("purchase_confirm")),
):
    """B-05：把 VALID_TRANSITIONS 声明、但此前 API 完全不可达的三个状态接线出来。

    - ``partial_arrival``：分批到货（confirmed/partial_arrival → partial_arrival），
      配合改造后的 /acceptance 可推进 accepted → /acceptance/confirm 入库；
    - ``cancelled``：取消未入库采购单（纯状态，不产生库存/应付账款）；
    - ``returned``：整单退货状态标记（stored → returned）。库存/应付冲正涉及
      COGS 与资金口径，本轮 N1 约束下不做，仅登记状态与审计。

    所有目标受 ``_validate_transition``（VALID_TRANSITIONS）约束，终态不可复活。
    """
    # R6 S-02：补齐日结锁，且必须在一切行锁之前（锁序约束见 settlement_guard 模块头）。
    # 此前是本文件唯一漏挂 ensure_settlement_open 的写端点，且先锁 PurchaseList、
    # 再由 guard 锁 Merchant，与「Merchant → 业务行」的统一锁序相反。
    await ensure_settlement_open(db, merchant.id)
    list_query = select(PurchaseList).where(PurchaseList.id == list_id).with_for_update()
    plist = (await db.execute(list_query)).scalar_one_or_none()
    if plist is None or plist.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="采购清单不存在")
    old_status = plist.status
    _validate_transition(old_status, body.target)
    plist.status = body.target
    db.add(
        AuditLog(
            merchant_id=merchant.id,
            action="purchase_transition",
            target_table="purchase_lists",
            target_id=str(plist.id),
            after_data={"status": plist.status, "from": old_status},
            reason=body.reason or "采购单状态流转",
            operator="merchant",
        )
    )
    await db.commit()
    return {
        "code": 0,
        "data": {"list_id": str(plist.id), "from": old_status, "status": plist.status},
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fmt_q(value) -> str:
    if value is None:
        return "?"
    return str(float(value))


def _purchase_inventory_idem_key(plist_id: uuid.UUID, item_id: uuid.UUID) -> str:
    """采购确认产生的库存流水幂等键（跨端/重试兜底）。

    源串 "purchase-accept:{list_id}:{item_id}" 长 89 字符，超出
    inventory_records.idempotency_key 的 VARCHAR(64) 列宽（PG 会直接拒写），
    故对源串取 sha256 前 40 位压缩为 56 字符：同一条 (list, item) 永远
    得到同一个键，(merchant_id, idempotency_key) 唯一约束即可拦截重复入库。
    legacy /confirm 与 /acceptance/confirm 共用同一键空间，互相兜底。
    """
    digest = hashlib.sha256(f"purchase-accept:{plist_id}:{item_id}".encode()).hexdigest()[:40]
    return f"purchase-accept:{digest}"


def _gen_order_no(plist: PurchaseList) -> str:
    """Generate a human-readable order number from the purchase list."""
    if not plist or not plist.created_at:
        return f"PO-{str(plist.id)[:8].upper()}"
    d = plist.created_at
    return f"PO-{d.strftime('%Y%m%d')}-{str(plist.id)[:6].upper()}"
