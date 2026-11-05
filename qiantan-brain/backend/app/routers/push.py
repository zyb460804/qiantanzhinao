"""订阅消息推送 API — 经营日报主动触达（PRD docs/prd-daily-report-push.md）.

端点（信封 {code:0, data:...}）：
  PUT  /api/v1/push/settings   提醒开关（R5，默认开，存 Merchant.preferences）
  POST /api/v1/push/consent    订阅授权回执（允许=配额+1；拒绝=declined）
  GET  /api/v1/push/status     开关 / 剩余配额 / 最近事件时间
  POST /api/v1/push/evaluate   立即执行判定+下发（测试与调试入口，owner）

models/__init__.py 由并行任务占用不能改 —— 本模块不经其聚合导出模型，
直接 from app.models.push import ...；同时经由本模块的导入链把
push_consents / notification_logs 注册进 Base.metadata（create_all 路径）。
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.merchant import Merchant
from app.routers.staff import require_permission, require_role
from app.schemas.common import AnyResponse
from app.services.push_notice import (
    get_or_create_consent,
    last_event_at,
    process_merchant_push,
    push_enabled,
)


router = APIRouter(prefix="/api/v1/push", tags=["push"])


class PushSettingsRequest(BaseModel):
    enabled: bool


class PushConsentRequest(BaseModel):
    accepted: bool


@router.put("/settings", response_model=AnyResponse)
async def update_push_settings(
    body: PushSettingsRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _role=Depends(require_role("owner", "manager")),
):
    """R5 提醒开关：持久化到 Merchant.preferences["push_enabled"]（默认 true）。

    关闭后不再下发订阅消息（判定记 skipped_disabled）；首页日报卡片不受影响。
    """
    prefs = dict(merchant.preferences or {})
    prefs["push_enabled"] = bool(body.enabled)
    # 兼容历史键名：摊位设置页曾写 notification_enabled，两处开关必须同源
    prefs["notification_enabled"] = bool(body.enabled)
    # JSON 列整体替换（new dict），确保 SQLAlchemy 检测到变更
    merchant.preferences = prefs
    await db.commit()
    return {"code": 0, "data": {"enabled": prefs["push_enabled"]}}


@router.post("/consent", response_model=AnyResponse)
async def record_push_consent(
    body: PushConsentRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """订阅授权回执（R2）：wx.requestSubscribeMessage「允许」一次 = 配额 +1。

    微信一次性订阅消息机制（NG1）：每次授权只能下发一条；拒绝则记 declined，
    后续判定全部 skipped_no_quota，直到再次授权。
    """
    consent = await get_or_create_consent(db, merchant.id)
    if body.accepted:
        consent.status = "granted"
        consent.quota_remaining = (consent.quota_remaining or 0) + 1
        consent.last_subscribed_at = utc_now()
    else:
        consent.status = "declined"
    await db.commit()
    return {
        "code": 0,
        "data": {
            "status": consent.status,
            "quota_remaining": consent.quota_remaining,
            "last_subscribed_at": (
                consent.last_subscribed_at.isoformat() if consent.last_subscribed_at else None
            ),
        },
    }


@router.get("/status", response_model=AnyResponse)
async def get_push_status(
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """推送面板状态：开关（R5）/ 剩余配额 / 最近一次事件时间。"""
    enabled = push_enabled(merchant)
    consent = await get_or_create_consent(db, merchant.id)
    last_at = await last_event_at(db, merchant.id)
    await db.commit()  # get_or_create_consent 可能初始化授权行
    return {
        "code": 0,
        "data": {
            "enabled": enabled,
            "quota_remaining": consent.quota_remaining,
            "last_event_at": last_at,
        },
    }


@router.post("/evaluate", response_model=AnyResponse)
async def evaluate_push(
    merchant: Merchant = Depends(get_current_merchant),
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """立即执行「判定 → 频控 → 下发 → 落流水」完整链路（测试与调试入口）。

    鉴权：owner/manager（require_permission("view_profit")）；频控（P1-2）
    与降级（无微信凭证零外呼）语义与 worker 定时任务完全一致。
    """
    result = await process_merchant_push(db, merchant)
    return {"code": 0, "data": result}
