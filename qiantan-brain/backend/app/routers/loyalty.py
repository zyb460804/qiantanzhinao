"""熟客集点卡 API — 轻营销闭环（收款累点 / 集满立减 / 雷达回流）。

端点（信封 {code:0, data:...}）：
  GET  /api/v1/loyalty/settings            集点规则（每 N 元 1 点 / 抵扣比例 / 集满阈值）
  PUT  /api/v1/loyalty/settings            更新集点规则（owner/manager，存 Merchant.preferences）
  GET  /api/v1/loyalty                     集点排行（点数降序，附集满标记）
  GET  /api/v1/loyalty/{customer_name}     单熟客点数概览 + 近期流水

settings 是字面量路径，必须先于 /loyalty/{customer_name} 注册。
配置与 push_enabled 同款存 Merchant.preferences["loyalty"]，不新增 settings 表。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.sanitize import sanitize_display_name
from app.core.security import get_current_merchant
from app.database import get_db
from app.models.loyalty import LoyaltyEvent
from app.models.merchant import Merchant
from app.routers.staff import require_role
from app.schemas.common import AnyResponse
from app.services.loyalty import (
    LOYALTY_SETTING_BOUNDS,
    get_customer_loyalty,
    list_loyalty_ranking,
    normalize_loyalty_settings,
)


router = APIRouter(prefix="/api/v1/loyalty", tags=["loyalty"])


class LoyaltySettingsRequest(BaseModel):
    """集点规则更新 —— enabled 缺省保持原值，数值字段逐字段钳制边界。"""

    enabled: bool | None = None
    spend_per_point: int | None = Field(default=None)
    points_per_yuan: int | None = Field(default=None)
    threshold: int | None = Field(default=None)


def _settings_payload(settings: dict) -> dict:
    return {
        "enabled": bool(settings["enabled"]),
        "spend_per_point": int(settings["spend_per_point"]),
        "points_per_yuan": int(settings["points_per_yuan"]),
        "threshold": int(settings["threshold"]),
    }


@router.get("/settings", response_model=AnyResponse)
async def get_loyalty_settings(
    merchant: Merchant = Depends(get_current_merchant),
):
    """集点规则回显（POS 页徽标/抵扣文案与设置页共用）。"""
    return {"code": 0, "data": _settings_payload(normalize_loyalty_settings(merchant))}


@router.put("/settings", response_model=AnyResponse)
async def update_loyalty_settings(
    body: LoyaltySettingsRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _role=Depends(require_role("owner", "manager")),
):
    """更新集点规则 —— 老板/店长可改；收银员等角色 403（require_role）。

    数值字段越界返回 400 中文报错（沿用 operations 域「业务语义错误不落 422」口径）。
    """
    current = normalize_loyalty_settings(merchant)
    for key, (low, high) in LOYALTY_SETTING_BOUNDS.items():
        value = getattr(body, key)
        if value is None:
            continue
        if value < low or value > high:
            raise BizHTTPException(
                status_code=400,
                biz_code=ErrorCode.BAD_REQUEST,
                detail=f"{key} 取值需在 {low} ~ {high} 之间",
            )
        current[key] = int(value)
    if body.enabled is not None:
        current["enabled"] = bool(body.enabled)

    prefs = dict(merchant.preferences or {})
    prefs["loyalty"] = _settings_payload(current)
    # JSON 列整体替换（new dict），确保 SQLAlchemy 检测到变更
    merchant.preferences = prefs
    await db.commit()
    return {"code": 0, "data": _settings_payload(current)}


@router.get("", response_model=AnyResponse)
async def list_loyalty(
    limit: int = Query(50, ge=1, le=200),
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """集点排行：点数降序 + 集满标记（熟客雷达页排行/待发放列表数据源）。"""
    rows = await list_loyalty_ranking(db, merchant.id, limit)
    return {"code": 0, "data": rows}


@router.get("/{customer_name}", response_model=AnyResponse)
async def get_loyalty_detail(
    customer_name: str,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """单熟客点数概览 + 近期流水（POS 选择熟客时的徽标数据源）。"""
    name = sanitize_display_name(customer_name) or ""
    if not name.strip() or len(name) > 50:
        raise BizHTTPException(
            status_code=400, biz_code=ErrorCode.PARAM_MISSING, detail="客户名称不合法"
        )
    summary = await get_customer_loyalty(db, merchant.id, name)
    events = (
        (
            await db.execute(
                select(LoyaltyEvent)
                .where(
                    LoyaltyEvent.merchant_id == merchant.id,
                    LoyaltyEvent.customer_name == name,
                )
                .order_by(LoyaltyEvent.created_at.desc())
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    summary["events"] = [
        {
            "delta": int(event.delta),
            "balance_after": int(event.balance_after),
            "kind": event.kind,
            "note": event.note,
            "created_at": event.created_at.isoformat() if event.created_at else None,
        }
        for event in events
    ]
    return {"code": 0, "data": summary}
