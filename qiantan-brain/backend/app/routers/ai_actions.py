"""AI 行动执行 API (section 4.11) — 一键改价/生成采购单/清货/锁定批次。

核心升级：执行动作时调用真实业务服务，不只改状态。每个执行写 PriceHistory + AuditLog。
执行入口按 action_type 映射员工权限点（审计 M-1）：无权限角色 403。
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.pagination import sanitize_limit, sanitize_page
from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.ai_action import AIAction
from app.models.audit import AuditLog
from app.models.catalog import PriceHistory, ProductSKU
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.models.purchase import PurchaseItem, PurchaseList
from app.models.staff import ROLE_PERMISSIONS
from app.routers.staff import _resolve_operator_role
from app.schemas.ai_action import GenerateActionsRequest
from app.schemas.common import AnyResponse


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/ai-actions", tags=["ai-actions"])

_MAX_ACTION_PRICE = Decimal("1000000")
_MAX_ACTION_QTY = Decimal("100000")
_MAX_ACTION_COST = Decimal("1000000")

# 审计 M-1：action_type → 员工权限点映射（权限常量见 app/models/staff.py ROLE_PERMISSIONS）。
# 执行 AI 建议等同于直接做对应业务操作，必须过同一套角色权限门禁：
#   price/clearance 都是改价 → change_price；purchase 生成采购单 → purchase_confirm；
#   lock_batch 锁定批次扣减可用库存 → inventory_adjust；
#   未知类型兜底 view_profit（含经营数据查看的最弱权限，宁拒勿放）。
_ACTION_PERMISSION: dict[str, str] = {
    "price": "change_price",
    "clearance": "change_price",
    "purchase": "purchase_confirm",
    "lock_batch": "inventory_adjust",
}
_DEFAULT_ACTION_PERMISSION = "view_profit"


def _required_permission_for(action_type: str) -> str:
    """返回执行某类 AI 动作所需的权限点。"""
    return _ACTION_PERMISSION.get(action_type, _DEFAULT_ACTION_PERMISSION)


async def _ensure_action_permission(
    db: AsyncSession,
    merchant: Merchant,
    action_type: str,
    request: Request | None = None,
) -> tuple[str, uuid.UUID | None]:
    """校验当前角色可执行该 action_type，否则 403（实时核验 DB 员工状态与角色）。"""
    role, staff_id = await _resolve_operator_role(db, merchant, request)
    permission = _required_permission_for(action_type)
    if permission not in ROLE_PERMISSIONS.get(role, set()):
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail=f"当前角色（{role}）无权执行「{action_type}」类动作，需要「{permission}」权限",
        )
    return role, staff_id


@router.get("/pending", response_model=AnyResponse)
async def list_pending(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    actions = (
        (
            await db.execute(
                select(AIAction)
                .where(AIAction.merchant_id == merchant.id, AIAction.status == "pending")
                .order_by(AIAction.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "id": str(a.id),
                "action_type": a.action_type,
                "title": a.title,
                "payload": a.payload,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in actions
        ],
    }


@router.get("/history", response_model=AnyResponse)
async def list_history(
    page: int = 1,
    limit: int = 20,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # BUG-009：page=0 会产生负 OFFSET（生产 PG 直接 500），limit=-1/999999 会拉全表。
    # 统一收口到分页防护工具（合法区间内行为不变）。
    page = sanitize_page(page)
    limit = sanitize_limit(limit)
    offset = (page - 1) * limit
    actions = (
        (
            await db.execute(
                select(AIAction)
                .where(AIAction.merchant_id == merchant.id)
                .order_by(AIAction.created_at.desc())
                .offset(offset)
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
                "id": str(a.id),
                "action_type": a.action_type,
                "title": a.title,
                "status": a.status,
                "payload": a.payload,
                "result": a.result,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "executed_at": a.executed_at.isoformat() if a.executed_at else None,
            }
            for a in actions
        ],
    }


@router.post("/{action_id}/execute", response_model=AnyResponse)
async def execute_action(
    action_id: uuid.UUID,
    request: Request,
    body: dict | None = None,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Execute an AI action with real business side effects.

    action_type determines the actual operation:
      - price: update SKU default_sale_price + write PriceHistory
      - purchase: generate purchase list from payload
      - clearance: apply discount to SKU price
      - lock_batch: lock a batch via food_safety service
    """
    body = body or {}
    action = await db.scalar(
        select(AIAction)
        .where(AIAction.id == action_id, AIAction.merchant_id == merchant.id)
        .with_for_update()
    )
    if not action:
        raise HTTPException(status_code=404, detail="动作不存在")
    if action.status != "pending":
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"动作状态为 {action.status}，不可执行",
        )

    # 审计 M-1 / BE-013：按 action_type 过员工权限门禁（实时查 DB 员工状态与角色）
    _role, resolved_staff_id = await _ensure_action_permission(
        db, merchant, action.action_type, request
    )

    status = body.get("status", "executed")
    if status == "rejected":
        action.status = "rejected"
        action.executed_at = utc_now()
        await db.commit()
        return {
            "code": 0,
            "message": "已拒绝",
            "data": {"id": str(action.id), "status": "rejected"},
        }

    result_data: dict = {}
    payload = action.payload or {}

    try:
        if action.action_type == "price":
            # 一键改价：更新 SKU 售价 + 写 PriceHistory
            sku_id = uuid.UUID(payload["sku_id"]) if payload.get("sku_id") else None
            raw_price = payload.get("new_price", 0)
            if isinstance(raw_price, bool):
                raise ValueError("new_price 格式无效")
            try:
                new_price = Decimal(str(raw_price))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError("new_price 格式无效") from exc
            if (
                not sku_id
                or not new_price.is_finite()
                or new_price <= 0
                or new_price > _MAX_ACTION_PRICE
            ):
                raise ValueError("缺少 sku_id 或 new_price 超出允许范围")

            sku = await db.get(ProductSKU, sku_id)
            if not sku or sku.merchant_id != merchant.id:
                raise ValueError("SKU 不存在")
            old_price = sku.default_sale_price or Decimal("0")
            sku.default_sale_price = new_price
            db.add(
                PriceHistory(
                    merchant_id=merchant.id,
                    sku_id=sku.id,
                    old_price=old_price,
                    new_price=new_price,
                    reason="ai_discount",
                    source="ai",
                    changed_by="ai_action",
                )
            )
            result_data = {
                "sku_id": str(sku_id),
                "old_price": float(old_price),
                "new_price": float(new_price),
                "sku_name": sku.name,
            }

        elif action.action_type == "purchase":
            # 生成采购单（BE-024：写库前校验数值上下界与 product_id 存在性，避免 FK 500）
            items = payload.get("items", [])
            if not isinstance(items, list) or not items:
                raise ValueError("采购清单为空")
            raw_total_cost = payload.get("total_cost", 0)
            if isinstance(raw_total_cost, bool):
                raise HTTPException(status_code=422, detail="total_cost 必须为有效数字")
            try:
                total_cost = Decimal(str(raw_total_cost))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail="total_cost 必须为有效数字") from exc
            if not total_cost.is_finite() or total_cost < 0 or total_cost > _MAX_ACTION_COST * 100:
                raise HTTPException(status_code=422, detail="total_cost 超出允许范围")

            validated_items: list[tuple[int, Decimal, str, Decimal]] = []
            product_ids: set[int] = set()
            for item in items:
                if not isinstance(item, dict):
                    raise HTTPException(status_code=422, detail="采购项格式无效")
                raw_pid = item.get("product_id")
                if isinstance(raw_pid, bool) or raw_pid is None:
                    raise HTTPException(status_code=422, detail="product_id 必须为整数")
                try:
                    pid = int(raw_pid)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=422, detail="product_id 必须为整数") from exc
                raw_qty = item.get("qty", 0)
                raw_cost = item.get("cost", 0)
                if isinstance(raw_qty, bool) or isinstance(raw_cost, bool):
                    raise HTTPException(status_code=422, detail="采购数量或成本格式无效")
                try:
                    qty = Decimal(str(raw_qty))
                    cost = Decimal(str(raw_cost))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=422, detail="采购数量或成本格式无效") from exc
                if not qty.is_finite() or not (Decimal("0") < qty <= _MAX_ACTION_QTY):
                    raise HTTPException(
                        status_code=422,
                        detail=f"采购数量必须在 0（不含）到 {_MAX_ACTION_QTY} 之间",
                    )
                if not cost.is_finite() or not (Decimal("0") <= cost <= _MAX_ACTION_COST):
                    raise HTTPException(
                        status_code=422,
                        detail=f"采购单价必须在 0 到 {_MAX_ACTION_COST} 之间",
                    )
                unit = str(item.get("unit") or "斤").strip()[:16] or "斤"
                validated_items.append((pid, qty, unit, cost))
                product_ids.add(pid)

            existing_pids = set(
                (
                    await db.execute(
                        select(ProductCategory.id).where(ProductCategory.id.in_(product_ids))
                    )
                )
                .scalars()
                .all()
            )
            missing_pids = sorted(product_ids - existing_pids)
            if missing_pids:
                raise HTTPException(status_code=404, detail=f"商品不存在: {missing_pids}")

            plist = PurchaseList(
                merchant_id=merchant.id,
                status="draft",
                total_estimated_cost=total_cost,
                item_count=len(validated_items),
            )
            db.add(plist)
            await db.flush()
            for pid, qty, unit, cost in validated_items:
                db.add(
                    PurchaseItem(
                        list_id=plist.id,
                        merchant_id=merchant.id,
                        product_id=pid,
                        actual_qty=qty,
                        unit=unit,
                        estimated_unit_cost=cost,
                        status="pending",
                    )
                )
            await db.flush()
            result_data = {"list_id": str(plist.id), "item_count": len(validated_items)}

        elif action.action_type == "clearance":
            # 临期清货：批量为多个 SKU 降价（BE-024：写库前校验全部价格上下界）
            sku_updates = payload.get("skus", [])
            if not isinstance(sku_updates, list):
                raise HTTPException(status_code=422, detail="skus 必须为列表")
            parsed_updates: list[tuple[uuid.UUID, Decimal]] = []
            for s in sku_updates:
                if not isinstance(s, dict) or "sku_id" not in s or "new_price" not in s:
                    raise HTTPException(status_code=422, detail="清货项缺少 sku_id 或 new_price")
                try:
                    sid = uuid.UUID(str(s["sku_id"]))
                except (ValueError, TypeError) as exc:
                    raise ValueError("sku_id 格式无效") from exc
                raw_new = s["new_price"]
                if isinstance(raw_new, bool):
                    raise HTTPException(status_code=422, detail="清货价格必须为有效数字")
                try:
                    new_val = Decimal(str(raw_new))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise HTTPException(status_code=422, detail="清货价格必须为有效数字") from exc
                if not new_val.is_finite() or not (Decimal("0") < new_val <= _MAX_ACTION_PRICE):
                    raise HTTPException(
                        status_code=422,
                        detail=f"清货价格必须在 0（不含）到 {_MAX_ACTION_PRICE} 之间",
                    )
                parsed_updates.append((sid, new_val))

            sku_ids = [sid for sid, _ in parsed_updates]
            skus_by_id: dict = {}
            if sku_ids:
                skus_by_id = {
                    sku.id: sku
                    for sku in (
                        (
                            await db.execute(
                                select(ProductSKU).where(
                                    ProductSKU.id.in_(sku_ids),
                                    ProductSKU.merchant_id == merchant.id,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                }
            updated = []
            for sid, new in parsed_updates:
                sku = skus_by_id.get(sid)
                if sku:
                    old = sku.default_sale_price or Decimal("0")
                    sku.default_sale_price = new
                    db.add(
                        PriceHistory(
                            merchant_id=merchant.id,
                            sku_id=sku.id,
                            old_price=old,
                            new_price=new,
                            reason="clearance",
                            source="ai",
                            changed_by="ai_action",
                        )
                    )
                    updated.append(
                        {
                            "sku_id": str(sku.id),
                            "name": sku.name,
                            "old_price": float(old),
                            "new_price": float(new),
                        }
                    )
            result_data = {"updated": len(updated), "skus": updated}

        elif action.action_type == "lock_batch":
            batch_id = uuid.UUID(payload["batch_id"])
            from app.services.batch import lock_batch as do_lock

            batch = await do_lock(
                db,
                batch_id,
                merchant.id,
                reason=payload.get("reason", "AI检测到食品安全风险"),
                locked_by="ai_action",
            )
            result_data = {
                "batch_id": str(batch.id),
                "status": "locked",
                "remaining_qty": float(batch.remaining_qty),
            }

        else:
            raise ValueError(f"不支持的动作类型: {action.action_type}")

        action.status = "executed"
        action.result = result_data
        # 身份只来自可信凭证（token）：不再从 body 读取 executed_by，
        # 防止客户端伪造操作人。
        action.executed_by = str(resolved_staff_id) if resolved_staff_id else "merchant"
        action.executed_at = utc_now()

        db.add(
            AuditLog(
                merchant_id=merchant.id,
                action=f"ai_{action.action_type}",
                target_table="ai_actions",
                target_id=str(action.id),
                after_data=result_data,
                reason=action.title,
                operator="ai",
            )
        )
        await db.commit()

        return {
            "code": 0,
            "message": f"已执行: {action.title}",
            "data": {"id": str(action.id), "status": "executed", "result": result_data},
        }

    except HTTPException:
        await db.rollback()
        raise
    except ValueError as e:
        action.status = "failed"
        action.result = {"error": str(e)}
        action.executed_at = utc_now()
        await db.commit()
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        # 审计 M-1：内部异常不回传客户端（堆栈/驱动信息可被用于探测）。
        # 详情固定文案 + request_id 供客服对账；完整堆栈只进服务端日志与动作记录。
        request_id = uuid.uuid4().hex[:12]
        action.status = "failed"
        action.result = {"error": str(e), "request_id": request_id}
        action.executed_at = utc_now()
        await db.commit()
        logger.exception(
            "ai action execute failed: request_id=%s action=%s merchant=%s",
            request_id,
            action.id,
            merchant.id,
        )
        raise HTTPException(
            status_code=500,
            detail=f"执行失败，请稍后重试；如需反馈请提供追踪号 {request_id}",
        ) from e


@router.post("/generate", response_model=AnyResponse)
async def generate_actions(
    body: GenerateActionsRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Generate AI actions from analysis (called by the advice engine).

    Body: {actions: [{action_type, title, payload}]} — 强类型校验，
    action_type 仅允许 price/purchase/clearance/lock_batch，title 长度 1-100，
    单次最多 20 条。
    """
    created = []
    for a in body.actions:
        action = AIAction(
            merchant_id=merchant.id,
            action_type=a.action_type,
            title=a.title,
            payload=a.payload,
        )
        db.add(action)
        created.append(action)
    await db.commit()
    return {
        "code": 0,
        "message": f"已生成 {len(created)} 个动作",
        "data": [
            {"id": str(a.id), "action_type": a.action_type, "title": a.title} for a in created
        ],
    }
