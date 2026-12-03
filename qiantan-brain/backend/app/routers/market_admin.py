"""市场管理后台 API (section 4.18)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.market import (
    Market,
    MarketComplaint,
    MarketInspection,
    MarketMerchant,
)
from app.models.merchant import Merchant
from app.routers.staff import _resolve_operator_role
from app.schemas.common import AnyResponse


router = APIRouter(prefix="/api/v1/market-admin", tags=["market-admin"])


class CreateInspectionRequest(BaseModel):
    market_id: uuid.UUID
    inspector: str
    inspection_type: str = "food_safety"
    result: str = "pass"
    notes: str | None = None
    photos: str | None = None
    merchant_id: uuid.UUID | None = None


class CreateComplaintRequest(BaseModel):
    market_id: uuid.UUID
    complaint_type: str
    description: str
    complainant: str | None = None
    merchant_id: uuid.UUID | None = None


class ResolveComplaintRequest(BaseModel):
    resolution: str = ""


async def _require_market_admin_role(
    db: AsyncSession, merchant: Merchant, request: Request | None = None
) -> None:
    """校验当前操作者具备市场/租户/平台管理员角色（实时核验 DB 员工状态与角色）。"""
    role, _ = await _resolve_operator_role(db, merchant, request)
    if role not in ("market_admin", "tenant_admin", "platform_admin"):
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="仅市场/租户管理员可操作",
        )


# ═══ 市场 ═══


@router.get("/markets", response_model=AnyResponse)
async def list_markets(
    merchant: Merchant = Depends(get_current_merchant), db: AsyncSession = Depends(get_db)
):
    """获取市场列表 — 限定为当前商户已入场（MarketMerchant 关联）的市场。

    修复（审计 P1-加载通知列表数据泄露）：
    原实现返回系统中所有 active 市场，导致前端拉到全平台无关市场的通知。
    现通过 MarketMerchant 关联表只返回与当前商户关联的市场。
    """
    rows = (
        (
            await db.execute(
                select(Market)
                .join(MarketMerchant, MarketMerchant.market_id == Market.id)
                .where(
                    MarketMerchant.merchant_id == merchant.id,
                    Market.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )  # noqa: E712
    return {
        "code": 0,
        "data": [{"market_id": str(m.id), "name": m.name, "address": m.address} for m in rows],
    }


async def _require_market_member(
    db: AsyncSession, merchant_id: uuid.UUID, market_id: uuid.UUID
) -> None:
    """校验商户是否属于指定市场（通过 MarketMerchant 关联表）。

    修复（审计 P1-市场管理 API 权限语义错位）：原 /market-admin 写操作
    仅校验 get_current_merchant，任何登录摊贩都能创建市场通知；现对涉及
    market_id 的写操作（notices / inspections / complaints）校验该商户
    确实属于目标市场。create_market 因尚无"市场管理员"角色概念，暂加 TODO。
    """
    mm = (
        await db.execute(
            select(MarketMerchant).where(
                MarketMerchant.merchant_id == merchant_id,
                MarketMerchant.market_id == market_id,
            )
        )
    ).scalar_one_or_none()
    if mm is None:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="该商户不属于此市场，无权操作",
        )


@router.post("/markets", response_model=AnyResponse)
async def create_market(
    body: dict,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """创建市场 — 仅允许市场/租户/平台管理员创建。"""
    await _require_market_admin_role(db, merchant, request)
    # BUG-24：name 缺键此前 KeyError → 兜底 500「服务器开小差了」；补 422 校验，
    # name/address/contact 与全站同款净化 + 限长（列 String(100)/(200)/(50)），
    # 防市场名注入落库。
    raw_name = body.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise HTTPException(status_code=422, detail="市场名称不能为空")
    name = _sanitize_display_name(raw_name)
    if not name:
        raise HTTPException(status_code=422, detail="市场名称不能为空")
    if len(name) > 100:
        raise HTTPException(status_code=422, detail="市场名称不能超过 100 个字")
    address = body.get("address")
    if address is not None:
        address = _sanitize_display_name(str(address)) or None
        if address and len(address) > 200:
            raise HTTPException(status_code=422, detail="市场地址不能超过 200 个字")
    contact = body.get("contact")
    if contact is not None:
        contact = _sanitize_display_name(str(contact)) or None
        if contact and len(contact) > 50:
            raise HTTPException(status_code=422, detail="联系方式不能超过 50 个字")
    m = Market(name=name, address=address, contact=contact)
    db.add(m)
    await db.commit()
    await db.refresh(m)
    return {"code": 0, "data": {"market_id": str(m.id), "name": m.name}}


# ═══ 商户入场 ═══


@router.get("/merchants", response_model=AnyResponse)
async def list_market_merchants(
    market_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 校验当前商户属于该市场（审计 P0-1：原实现任意商户可枚举任意市场商户）
    await _require_market_member(db, merchant.id, market_id)
    rows = (
        (await db.execute(select(MarketMerchant).where(MarketMerchant.market_id == market_id)))
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "id": str(mm.id),
                "merchant_id": str(mm.merchant_id),
                "stall_number": mm.stall_number,
                "category": mm.category,
                "food_safety_score": mm.food_safety_score,
                "status": mm.status,
            }
            for mm in rows
        ],
    }


@router.post("/merchants", response_model=AnyResponse)
async def register_merchant(
    body: dict,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # BE-013：实时核验 DB 员工状态与角色
    await _require_market_admin_role(db, merchant, request)
    # BE-027：捕获缺失/非法 UUID，返回 422 而非 500
    try:
        market_id = uuid.UUID(str(body["market_id"]))
        target_merchant_id = uuid.UUID(str(body["merchant_id"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422, detail="market_id 和 merchant_id 必须为有效的 UUID"
        ) from exc
    await _require_market_member(db, merchant.id, market_id)
    # 修复（审计 C-10）：跨租户保护 — 目标商户必须与操作者同租户。
    target = await db.get(Merchant, target_merchant_id)
    if target is None:
        raise HTTPException(status_code=404, detail="目标商户不存在")
    # 修复（F4 双 None 误判）：fail-closed：任一方为 None 即拒绝。
    merchant_tid = getattr(merchant, "tenant_id", None)
    target_tid = getattr(target, "tenant_id", None)
    if merchant_tid is None or target_tid is None or merchant_tid != target_tid:
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="跨租户操作禁止",
        )
    stall_number = body.get("stall_number")
    if stall_number is not None:
        stall_number = _sanitize_display_name(str(stall_number)) or None
        if stall_number and len(stall_number) > 20:
            raise HTTPException(status_code=422, detail="摊位号不能超过 20 个字")
    category = body.get("category")
    if category is not None:
        category = _sanitize_display_name(str(category)) or None
        if category and len(category) > 30:
            raise HTTPException(status_code=422, detail="经营品类不能超过 30 个字")
    license_number = body.get("license_number")
    if license_number is not None:
        license_number = _sanitize_display_name(str(license_number)) or None
        if license_number and len(license_number) > 50:
            raise HTTPException(status_code=422, detail="营业执照号不能超过 50 个字")
    mm = MarketMerchant(
        market_id=market_id,
        merchant_id=target_merchant_id,
        stall_number=stall_number,
        category=category,
        license_number=license_number,
    )
    db.add(mm)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="该商户已入驻此市场",
        ) from exc
    return {"code": 0, "data": {"id": str(mm.id), "stall_number": mm.stall_number}}


# ═══ 巡检 ═══


@router.get("/inspections", response_model=AnyResponse)
async def list_inspections(
    market_id: uuid.UUID,
    limit: int = Query(30, ge=1, le=100),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 校验当前商户属于该市场（审计 P0-1）
    await _require_market_member(db, merchant.id, market_id)
    rows = (
        (
            await db.execute(
                select(MarketInspection)
                .where(MarketInspection.market_id == market_id)
                .order_by(MarketInspection.created_at.desc())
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
                "inspector": i.inspector,
                "type": i.inspection_type,
                "result": i.result,
                "notes": i.notes,
                "created_at": i.created_at.isoformat() if i.created_at else None,
            }
            for i in rows
        ],
    }


@router.post("/inspections", response_model=AnyResponse)
async def create_inspection(
    body: CreateInspectionRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 修复（审计 R1 / BE-013）：写巡检必须具有市场/租户/平台管理员角色。
    await _require_market_admin_role(db, merchant, request)
    market_id = body.market_id
    # 校验当前商户属于该市场（审计 P1-权限语义错位）
    await _require_market_member(db, merchant.id, market_id)
    # 修复（审计 R1）：若指定目标商户，必须校验其属于同一市场。
    if body.merchant_id is not None:
        await _require_market_member(db, body.merchant_id, market_id)
    i = MarketInspection(
        market_id=market_id,
        inspector=body.inspector,
        inspection_type=body.inspection_type,
        result=body.result,
        notes=body.notes,
        photos=body.photos,
        merchant_id=body.merchant_id,
    )
    db.add(i)
    await db.commit()
    return {"code": 0, "data": {"id": str(i.id), "result": i.result}}


# ═══ 投诉 ═══


@router.get("/complaints", response_model=AnyResponse)
async def list_complaints(
    market_id: uuid.UUID,
    status: str | None = None,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 校验当前商户属于该市场（审计 P0-1）
    await _require_market_member(db, merchant.id, market_id)
    filters = [MarketComplaint.market_id == market_id]
    if status:
        filters.append(MarketComplaint.status == status)
    rows = (
        (
            await db.execute(
                select(MarketComplaint)
                .where(*filters)
                .order_by(MarketComplaint.created_at.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    return {
        "code": 0,
        "data": [
            {
                "id": str(c.id),
                "complainant": c.complainant,
                "type": c.complaint_type,
                "description": c.description,
                "status": c.status,
                "resolution": c.resolution,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in rows
        ],
    }


@router.post("/complaints", response_model=AnyResponse)
async def create_complaint(
    body: CreateComplaintRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 修复（审计 R1 / BE-013）：写投诉必须具有市场/租户/平台管理员角色。
    await _require_market_admin_role(db, merchant, request)
    market_id = body.market_id
    # 校验当前商户属于该市场（审计 P1-权限语义错位）
    await _require_market_member(db, merchant.id, market_id)
    # 修复（审计 R1）：若指定被投诉商户，必须校验其属于同一市场。
    if body.merchant_id is not None:
        await _require_market_member(db, body.merchant_id, market_id)
    c = MarketComplaint(
        market_id=market_id,
        complainant=body.complainant,
        complaint_type=body.complaint_type,
        description=body.description,
        merchant_id=body.merchant_id,
    )
    db.add(c)
    await db.commit()
    return {"code": 0, "data": {"id": str(c.id), "status": "open"}}


@router.put("/complaints/{complaint_id}/resolve", response_model=AnyResponse)
async def resolve_complaint(
    complaint_id: uuid.UUID,
    body: ResolveComplaintRequest,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    # 修复（审计 R1 / BE-013）：处置投诉必须具有市场/租户/平台管理员角色。
    await _require_market_admin_role(db, merchant, request)
    c = await db.get(MarketComplaint, complaint_id)
    if not c:
        raise HTTPException(status_code=404, detail="投诉不存在")
    # 校验当前商户属于投诉所在市场（审计 P0-1：原实现任意商户可处置他人投诉）
    await _require_market_member(db, merchant.id, c.market_id)
    c.status = "resolved"
    c.resolution = body.resolution
    c.resolved_at = utc_now()
    await db.commit()
    return {"code": 0, "message": "投诉已处理"}
