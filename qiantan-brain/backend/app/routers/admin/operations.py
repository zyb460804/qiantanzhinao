"""管理后台运营中心 API — AiOps / 设备监控 / Dashboard 增强。

所有数据来自真实数据库查询，替代前端 Mock 数据。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.admin_permissions import (
    AI_ACTION_READ,
    DASHBOARD_READ,
    DEAD_LETTER_MANAGE,
    EXPORT_DATA,
    MARKET_OPS_WRITE,
    TENANT_READ,
    require_admin_permission,
)
from app.core.admin_security import get_current_admin
from app.core.audit import log_action
from app.core.export import export_csv_response
from app.core.timezone import cst_day_bounds_utc, cst_today, utc_now
from app.database import get_db
from app.models.admin_audit import AdminAuditLog
from app.models.ai_action import AIAction
from app.models.device import Device
from app.models.merchant import Merchant
from app.models.saas import (
    Invoice,
    Plan,
    PlatformAdmin,
    Subscription,
    Tenant,
    UsageRecord,
)


router = APIRouter(
    prefix="/api/admin",
    tags=["admin-operations"],
    dependencies=[Depends(require_admin_permission(DASHBOARD_READ))],
)

DEVICE_HEARTBEAT_TIMEOUT = timedelta(hours=1)


def _escape_like(value: str) -> str:
    """转义 LIKE/ILIKE 通配符，避免 % / _ 被解释为通配匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _device_status(device: Device, now: datetime) -> str:
    """Classify a device from activation, error and heartbeat state."""
    if not device.is_active:
        return "offline"
    if device.last_error:
        return "warning"
    heartbeat = device.last_heartbeat
    if heartbeat is None:
        return "offline"
    if heartbeat.tzinfo is not None:
        heartbeat = heartbeat.astimezone(UTC).replace(tzinfo=None)
    return "online" if heartbeat >= now - DEVICE_HEARTBEAT_TIMEOUT else "offline"


# ────────────────────────────────────────────────────────────
# AiOps — AI Action 聚合
# ────────────────────────────────────────────────────────────


class AIActionItem(BaseModel):
    id: str
    tenant_name: str | None
    action_type: str
    title: str
    executed: bool
    result: str | None
    detail: str | None
    created_at: str | None


class AIActionListResponse(BaseModel):
    items: list[AIActionItem]
    total: int
    stats: dict


def _action_result_label(action: AIAction) -> str | None:
    """Map the persisted action state to the compact label used by the admin UI."""
    if action.status == "executed":
        return "success"
    if action.status == "failed":
        return "failed"
    return None


def _action_detail(action: AIAction) -> str | None:
    """Render JSON payload/result as readable text without leaking Python repr values."""
    detail = action.result if action.result is not None else action.payload
    if detail is None:
        return None
    return json.dumps(detail, ensure_ascii=False, default=str)


@router.get("/aiops/actions")
async def list_ai_actions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    action_type: str | None = None,
    db: AsyncSession = Depends(get_db),
    _ai_permission=Depends(require_admin_permission(AI_ACTION_READ)),
) -> AIActionListResponse:
    """获取 AI Action 列表（通过 Merchant 归属聚合到所有租户）。"""
    count_query = select(func.count(AIAction.id))
    executed_query = select(func.count(AIAction.id)).where(AIAction.status == "executed")
    if action_type:
        count_query = count_query.where(AIAction.action_type == action_type)
        executed_query = executed_query.where(AIAction.action_type == action_type)

    total = await db.scalar(count_query) or 0
    executed_count = await db.scalar(executed_query) or 0

    query = (
        select(AIAction, Tenant.name)
        .select_from(AIAction)
        .outerjoin(Merchant, AIAction.merchant_id == Merchant.id)
        .outerjoin(Tenant, Merchant.tenant_id == Tenant.id)
    )
    if action_type:
        query = query.where(AIAction.action_type == action_type)
    query = (
        query.order_by(desc(AIAction.created_at)).offset((page - 1) * page_size).limit(page_size)
    )
    rows = (await db.execute(query)).all()

    items = [
        AIActionItem(
            id=str(action.id),
            tenant_name=tenant_name,
            action_type=action.action_type,
            title=action.title,
            executed=action.status == "executed",
            result=_action_result_label(action),
            detail=_action_detail(action),
            created_at=action.created_at.isoformat() if action.created_at else None,
        )
        for action, tenant_name in rows
    ]

    return AIActionListResponse(
        items=items,
        total=total,
        stats={
            "total": total,
            "executed": executed_count,
            "success": executed_count,
            "adoption_rate": f"{(executed_count / max(total, 1) * 100):.1f}%",
        },
    )


@router.get("/aiops/stats")
async def get_aiops_stats(
    db: AsyncSession = Depends(get_db),
    _ai_permission=Depends(require_admin_permission(AI_ACTION_READ)),
):
    """获取 AiOps 整体统计数据。"""
    total_actions = await db.scalar(select(func.count(AIAction.id))) or 0
    executed = (
        await db.scalar(select(func.count(AIAction.id)).where(AIAction.status == "executed")) or 0
    )
    failed = (
        await db.scalar(select(func.count(AIAction.id)).where(AIAction.status == "failed")) or 0
    )

    type_result = await db.execute(
        select(AIAction.action_type, func.count(AIAction.id))
        .group_by(AIAction.action_type)
        .order_by(desc(func.count(AIAction.id)))
        .limit(10)
    )
    by_type = {row[0]: row[1] for row in type_result.fetchall()}

    # AI 问数计量（2026-10-24 新增）：advisor/ask 的 ai_ask 指标聚合
    from app.models.saas import UsageRecord

    # R9：按 CST 业务日统计。服务器为 UTC 时 date.today() 会跨日错 8 小时，
    # 与本项目统一 CST 口径（core/timezone.py）不一致。
    _today = cst_today().isoformat()
    ai_ask_today = (
        await db.scalar(
            select(func.coalesce(func.sum(UsageRecord.value), 0)).where(
                UsageRecord.metric == "ai_ask", UsageRecord.recorded_date == _today
            )
        )
        or 0
    )
    ai_ask_total = (
        await db.scalar(
            select(func.coalesce(func.sum(UsageRecord.value), 0)).where(
                UsageRecord.metric == "ai_ask"
            )
        )
        or 0
    )
    ai_ask_tenants = (
        await db.scalar(
            select(func.count(func.distinct(UsageRecord.tenant_id))).where(
                UsageRecord.metric == "ai_ask"
            )
        )
        or 0
    )

    return {
        "total_actions": total_actions,
        "executed": executed,
        "successful": executed,
        "failed": failed,
        "adoption_rate": f"{(executed / max(total_actions, 1) * 100):.1f}%",
        "by_type": by_type,
        "ai_ask": {
            "today": ai_ask_today,
            "total": ai_ask_total,
            "active_tenants": ai_ask_tenants,
        },
    }


# ────────────────────────────────────────────────────────────
# 设备监控
# ────────────────────────────────────────────────────────────


class DeviceItem(BaseModel):
    id: str
    tenant_id: str | None
    tenant_name: str | None
    merchant_id: str
    merchant_name: str | None
    device_type: str
    device_name: str
    serial_number: str | None
    firmware_version: str | None
    status: str
    last_heartbeat: str | None
    last_error: str | None
    created_at: str | None


class DeviceListResponse(BaseModel):
    items: list[DeviceItem]
    total: int
    online: int
    offline: int
    warning: int


@router.get("/devices")
async def list_devices(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    device_type: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> DeviceListResponse:
    """获取设备列表（所有租户聚合），支持服务端搜索、状态/类型过滤与分页。"""
    now = datetime.now(UTC).replace(tzinfo=None)
    heartbeat_threshold = now - DEVICE_HEARTBEAT_TIMEOUT

    filters: list = []
    if device_type:
        filters.append(Device.device_type == device_type)
    if status_filter:
        if status_filter not in ("online", "offline", "warning"):
            raise HTTPException(status_code=400, detail="状态筛选须为 online/offline/warning")
        if status_filter == "online":
            filters.append(
                and_(
                    Device.is_active.is_(True),
                    Device.last_error.is_(None),
                    Device.last_heartbeat.isnot(None),
                    Device.last_heartbeat >= heartbeat_threshold,
                )
            )
        elif status_filter == "warning":
            filters.append(and_(Device.is_active.is_(True), Device.last_error.isnot(None)))
        else:
            filters.append(
                or_(
                    Device.is_active.is_(False),
                    Device.last_heartbeat.is_(None),
                    Device.last_heartbeat < heartbeat_threshold,
                )
            )
    if search:
        pattern = f"%{_escape_like(search)}%"
        filters.append(
            or_(
                Device.device_name.ilike(pattern, escape="\\"),
                Device.serial_number.ilike(pattern, escape="\\"),
                Device.firmware_version.ilike(pattern, escape="\\"),
                Merchant.name.ilike(pattern, escape="\\"),
                Tenant.name.ilike(pattern, escape="\\"),
            )
        )

    base_join = (
        select(Device)
        .outerjoin(Merchant, Device.merchant_id == Merchant.id)
        .outerjoin(Tenant, Merchant.tenant_id == Tenant.id)
    )

    count_result = await db.execute(
        select(
            func.count(Device.id),
            func.sum(
                case(
                    (
                        and_(
                            Device.is_active.is_(True),
                            Device.last_error.is_(None),
                            Device.last_heartbeat.isnot(None),
                            Device.last_heartbeat >= heartbeat_threshold,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            func.sum(
                case(
                    (
                        and_(
                            Device.is_active.is_(True),
                            Device.last_error.isnot(None),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
        )
        .outerjoin(Merchant, Device.merchant_id == Merchant.id)
        .outerjoin(Tenant, Merchant.tenant_id == Tenant.id)
        .where(*filters)
    )
    total, online, warning = count_result.one()
    total = int(total or 0)
    online = int(online or 0)
    warning = int(warning or 0)
    offline = max(0, total - online - warning)

    query = (
        base_join.where(*filters)
        .order_by(desc(Device.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    devices = result.scalars().all()

    # 批量加载关联数据
    merchant_ids = list({d.merchant_id for d in devices})
    merchants: dict = {}
    merchant_map: dict = {}
    tenant_map: dict = {}
    if merchant_ids:
        m_result = await db.execute(select(Merchant).where(Merchant.id.in_(merchant_ids)))
        merchants = {m.id: m for m in m_result.scalars().all()}
        merchant_map = {m.id: m.name for m in merchants.values()}

        tenant_ids_set = list({m.tenant_id for m in merchants.values() if m.tenant_id})
        if tenant_ids_set:
            t_result = await db.execute(select(Tenant).where(Tenant.id.in_(tenant_ids_set)))
            tenant_map = {t.id: t.name for t in t_result.scalars().all()}

    items = []
    for d in devices:
        m = merchants.get(d.merchant_id)
        status = _device_status(d, now)
        items.append(
            DeviceItem(
                id=str(d.id),
                tenant_id=str(m.tenant_id) if m and m.tenant_id else None,
                tenant_name=tenant_map.get(m.tenant_id) if m else None,
                merchant_id=str(d.merchant_id),
                merchant_name=merchant_map.get(d.merchant_id),
                device_type=d.device_type,
                device_name=d.device_name,
                serial_number=d.serial_number,
                firmware_version=d.firmware_version,
                status=status,
                last_heartbeat=d.last_heartbeat.isoformat() if d.last_heartbeat else None,
                last_error=d.last_error,
                created_at=d.created_at.isoformat() if d.created_at else None,
            )
        )

    return DeviceListResponse(
        items=items,
        total=total,
        online=online,
        offline=offline,
        warning=warning,
    )


# ────────────────────────────────────────────────────────────
# 租户批量导出（按 ID 或当前筛选结果）
# ────────────────────────────────────────────────────────────


class TenantBatchExportRequest(BaseModel):
    ids: list[str] = Field(default_factory=list)
    search: str | None = None
    status: str | None = None
    reason: str | None = None


@router.post("/export/tenants/batch")
async def export_tenants_batch(
    req: TenantBatchExportRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: PlatformAdmin = Depends(get_current_admin),
    _perm=Depends(require_admin_permission(EXPORT_DATA)),
):
    """按租户 ID（或当前筛选条件）导出 CSV — 高风险操作，需审计。"""
    from uuid import UUID

    filters: list = []
    if req.ids:
        ids: list[UUID] = []
        for raw_id in req.ids:
            try:
                ids.append(UUID(raw_id))
            except ValueError:
                raise HTTPException(status_code=400, detail=f"无效的租户 ID: {raw_id}") from None
        filters.append(Tenant.id.in_(ids))
    if req.search:
        pattern = f"%{_escape_like(req.search)}%"
        filters.append(
            or_(
                Tenant.name.ilike(pattern, escape="\\"),
                Tenant.slug.ilike(pattern, escape="\\"),
            )
        )
    if req.status:
        filters.append(Tenant.status == req.status)

    result = await db.execute(select(Tenant).where(*filters).order_by(Tenant.created_at.desc()))
    tenants = result.scalars().all()

    await log_action(
        db,
        admin.id,
        admin.email,
        "export",
        resource_type="export",
        resource_id="tenants",
        detail={
            "data_type": "tenants",
            "ids_count": len(req.ids),
            "filter_search": req.search,
            "filter_status": req.status,
            "reason": req.reason,
        },
        request=request,
    )
    await db.commit()

    return export_csv_response(
        [
            {
                "ID": str(tenant.id),
                "名称": tenant.name,
                "Slug": tenant.slug,
                "状态": tenant.status,
                "联系邮箱": tenant.contact_email or "",
                "联系电话": tenant.contact_phone or "",
                "试用到期": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else "",
                "创建时间": tenant.created_at.isoformat() if tenant.created_at else "",
            }
            for tenant in tenants
        ],
        "tenants",
    )


# ────────────────────────────────────────────────────────────
# Dashboard 增强 — 活动流 + 待办
# ────────────────────────────────────────────────────────────


class ActivityItem(BaseModel):
    id: str
    type: str  # subscription/renewal/signup/alert/admin_action/device
    title: str
    description: str | None
    time: str
    tenant_id: str | None
    tenant_name: str | None
    target_path: str


class TodoItem(BaseModel):
    id: str
    type: str  # expiring_subscription/overdue_invoice/quota_warning/trial_expiring/device_offline
    title: str
    description: str | None
    priority: str  # high/medium/low
    tenant_id: str | None
    tenant_name: str | None
    target_path: str
    due_at: str | None = None


class EnhancedDashboardResponse(BaseModel):
    activities: list[ActivityItem]
    todos: list[TodoItem]


@router.get("/dashboard/activities", response_model=EnhancedDashboardResponse)
async def get_dashboard_activities(db: AsyncSession = Depends(get_db)):
    """获取 Dashboard 活动流和待办列表（替代 Mock 数据）。"""
    now = datetime.now(UTC).replace(tzinfo=None)

    # ── 活动流：最近订阅变更 + 新注册 + 管理员操作 ──
    activities: list[ActivityItem] = []

    # 最近 5 个订阅
    sub_result = await db.execute(
        select(Subscription, Tenant)
        .outerjoin(Tenant, Tenant.id == Subscription.tenant_id)
        .order_by(desc(Subscription.created_at))
        .limit(5)
    )
    for subscription, tenant in sub_result.all():
        activities.append(
            ActivityItem(
                id=str(subscription.id),
                type="subscription",
                title=f"{tenant.name if tenant else '未知'} 开通了订阅",
                description=f"状态: {subscription.status}",
                time=subscription.created_at.isoformat() if subscription.created_at else "",
                tenant_id=str(subscription.tenant_id),
                tenant_name=tenant.name if tenant else None,
                target_path="/subscriptions",
            )
        )

    # 最近 5 个新注册租户
    tenant_result = await db.execute(select(Tenant).order_by(desc(Tenant.created_at)).limit(5))
    for t in tenant_result.scalars().all():
        activities.append(
            ActivityItem(
                id=str(t.id),
                type="signup",
                title=f"{t.name} 新注册",
                description=f"状态: {t.status}",
                time=t.created_at.isoformat() if t.created_at else "",
                tenant_id=str(t.id),
                tenant_name=t.name,
                target_path=f"/tenants/{t.id}",
            )
        )

    # 最近 5 条管理员操作
    audit_result = await db.execute(
        select(AdminAuditLog).order_by(desc(AdminAuditLog.created_at)).limit(5)
    )
    for audit in audit_result.scalars().all():
        activities.append(
            ActivityItem(
                id=str(audit.id),
                type="admin_action",
                title=f"{audit.admin_email} {audit.action}",
                description=audit.resource_type,
                time=audit.created_at.isoformat() if audit.created_at else "",
                tenant_id=None,
                tenant_name=None,
                target_path="/audit",
            )
        )

    # 按时间排序取最近 15 条
    activities.sort(key=lambda x: x.time, reverse=True)
    activities = activities[:15]

    # ── 待办：即将到期订阅 / 逾期账单 / 配额告警 / 试用即将到期 ──
    todos: list[TodoItem] = []

    # 即将到期订阅（7天内）
    week_later = now + timedelta(days=7)
    expiring_result = await db.execute(
        select(Subscription, Tenant)
        .join(Tenant, Tenant.id == Subscription.tenant_id)
        .where(
            Subscription.status == "active",
            Subscription.current_period_end.isnot(None),
            Subscription.current_period_end <= week_later,
            Subscription.current_period_end >= now,
        )
    )
    for subscription, tenant in expiring_result.all():
        expiry_date = (
            subscription.current_period_end.strftime("%Y-%m-%d")
            if subscription.current_period_end
            else "近期"
        )
        todos.append(
            TodoItem(
                id=f"exp-{subscription.id}",
                type="expiring_subscription",
                title="订阅即将到期",
                description=f"{tenant.name} 的订阅将于 {expiry_date} 到期",
                priority="high",
                tenant_id=str(tenant.id),
                tenant_name=tenant.name,
                target_path="/subscriptions",
                due_at=(
                    subscription.current_period_end.isoformat()
                    if subscription.current_period_end
                    else None
                ),
            )
        )

    # 逾期账单
    overdue_result = await db.execute(
        select(Invoice, Tenant)
        .join(Tenant, Tenant.id == Invoice.tenant_id)
        .where(
            Invoice.status == "overdue",
        )
        .limit(10)
    )
    for invoice, tenant in overdue_result.all():
        todos.append(
            TodoItem(
                id=f"inv-{invoice.id}",
                type="overdue_invoice",
                title=f"账单逾期 ¥{invoice.amount}",
                description=f"{tenant.name} 账单 {invoice.invoice_no} 已逾期",
                priority="high",
                tenant_id=str(tenant.id),
                tenant_name=tenant.name,
                target_path="/invoices",
                due_at=invoice.due_date.isoformat() if invoice.due_date else None,
            )
        )

    # 试用即将到期
    trial_result = await db.execute(
        select(Tenant).where(
            Tenant.status == "trial",
            Tenant.trial_ends_at.isnot(None),
            Tenant.trial_ends_at <= week_later,
            Tenant.trial_ends_at >= now,
        )
    )
    for t in trial_result.scalars().all():
        trial_end = t.trial_ends_at.strftime("%Y-%m-%d") if t.trial_ends_at else "近期"
        todos.append(
            TodoItem(
                id=f"trial-{t.id}",
                type="trial_expiring",
                title="试用即将到期",
                description=f"{t.name} 试用将于 {trial_end} 到期",
                priority="medium",
                tenant_id=str(t.id),
                tenant_name=t.name,
                target_path=f"/tenants/{t.id}",
                due_at=t.trial_ends_at.isoformat() if t.trial_ends_at else None,
            )
        )

    # 本月 API 调用超过套餐 80% 的租户。
    month_prefix = cst_today().strftime("%Y-%m")
    quota_result = await db.execute(
        select(
            Tenant,
            Plan,
            func.coalesce(func.sum(UsageRecord.value), 0),
        )
        .join(Plan, Plan.id == Tenant.plan_id)
        .outerjoin(
            UsageRecord,
            and_(
                UsageRecord.tenant_id == Tenant.id,
                UsageRecord.metric == "api_calls",
                UsageRecord.recorded_date.like(f"{month_prefix}%"),
            ),
        )
        .where(Tenant.status.in_(["trial", "active"]))
        .group_by(Tenant.id, Plan.id)
    )
    for tenant, plan, api_calls in quota_result.all():
        limit = plan.max_api_calls_monthly
        usage_percent = round(int(api_calls or 0) / limit * 100, 1) if limit > 0 else 0
        if usage_percent < 80:
            continue
        todos.append(
            TodoItem(
                id=f"quota-{tenant.id}",
                type="quota_warning",
                title=f"API 配额已使用 {usage_percent:.1f}%",
                description=(f"{tenant.name} 本月已使用 {int(api_calls or 0):,} / {limit:,} 次"),
                priority="high" if usage_percent >= 100 else "medium",
                tenant_id=str(tenant.id),
                tenant_name=tenant.name,
                target_path=f"/usage?tenant_id={tenant.id}",
            )
        )

    # 停用、心跳超时或上报错误的设备。
    heartbeat_threshold = now - DEVICE_HEARTBEAT_TIMEOUT
    device_result = await db.execute(
        select(Device, Tenant)
        .join(Merchant, Merchant.id == Device.merchant_id)
        .outerjoin(Tenant, Tenant.id == Merchant.tenant_id)
        .where(
            or_(
                Device.is_active.is_(False),
                Device.last_error.isnot(None),
                Device.last_heartbeat.is_(None),
                Device.last_heartbeat < heartbeat_threshold,
            )
        )
        .order_by(Device.last_heartbeat.asc())
        .limit(10)
    )
    for device, tenant in device_result.all():
        has_error = bool(device.last_error)
        todos.append(
            TodoItem(
                id=f"device-{device.id}",
                type="device_warning" if has_error else "device_offline",
                title="设备上报异常" if has_error else "设备离线",
                description=(
                    f"{device.device_name}: {device.last_error}"
                    if has_error
                    else f"{device.device_name} 超过 1 小时未上报心跳"
                ),
                priority="high" if has_error else "medium",
                tenant_id=str(tenant.id) if tenant else None,
                tenant_name=tenant.name if tenant else None,
                target_path="/monitoring?tab=devices",
                due_at=device.last_heartbeat.isoformat() if device.last_heartbeat else None,
            )
        )

    priority_order = {"high": 0, "medium": 1, "low": 2}
    todos.sort(key=lambda item: priority_order.get(item.priority, 3))

    return EnhancedDashboardResponse(activities=activities, todos=todos[:25])


# ────────────────────────────────────────────────────────────
# 运维监控 — 平台健康、设备心跳、请求量与 AI 任务
# ────────────────────────────────────────────────────────────


class MonitoringTrendItem(BaseModel):
    date: str
    api_calls: int
    ai_actions: int
    ai_failures: int


class MonitoringCheck(BaseModel):
    key: str
    name: str
    status: str
    value: str
    detail: str


class MonitoringOverview(BaseModel):
    status: str
    health_score: int
    refreshed_at: str
    range_days: int
    request_total: int
    today_requests: int
    average_daily_requests: float
    active_tenants: int
    device_total: int
    device_online: int
    device_stale: int
    device_errors: int
    ai_action_total: int
    ai_action_failed: int
    ai_success_rate: float
    checks: list[MonitoringCheck]
    trend: list[MonitoringTrendItem]


@router.get("/monitoring/overview", response_model=MonitoringOverview)
async def get_monitoring_overview(
    days: int = Query(1, ge=1, le=30),
    db: AsyncSession = Depends(get_db),
):
    """Build a truthful operational snapshot from persisted platform data."""
    from app.core.health_monitor import get_db_connectivity

    now = datetime.now(UTC)
    now_naive = now.replace(tzinfo=None)
    today = cst_today()
    start_date = today - timedelta(days=days - 1)
    start_datetime = cst_day_bounds_utc(start_date)[0]
    heartbeat_threshold = now_naive - DEVICE_HEARTBEAT_TIMEOUT

    db_ok = await get_db_connectivity(db)

    usage_result = await db.execute(
        select(UsageRecord.recorded_date, func.sum(UsageRecord.value))
        .where(
            UsageRecord.metric == "api_calls",
            UsageRecord.recorded_date >= start_date.isoformat(),
        )
        .group_by(UsageRecord.recorded_date)
    )
    requests_by_date = {str(row[0]): int(row[1] or 0) for row in usage_result}
    request_total = sum(requests_by_date.values())

    device_result = await db.execute(
        select(
            func.count(Device.id),
            func.sum(
                case(
                    (
                        (Device.is_active == True)  # noqa: E712
                        & (Device.last_heartbeat >= heartbeat_threshold),
                        1,
                    ),
                    else_=0,
                )
            ),
            func.sum(
                case(
                    (
                        (Device.is_active == True)  # noqa: E712
                        & or_(
                            Device.last_heartbeat.is_(None),
                            Device.last_heartbeat < heartbeat_threshold,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            func.sum(case((Device.last_error.isnot(None), 1), else_=0)),
        )
    )
    device_total, device_online, device_stale, device_errors = device_result.one()
    device_total = int(device_total or 0)
    device_online = int(device_online or 0)
    device_stale = int(device_stale or 0)
    device_errors = int(device_errors or 0)

    day_keys = [(start_date + timedelta(days=offset)).isoformat() for offset in range(days)]
    day_ends = [
        cst_day_bounds_utc(start_date + timedelta(days=offset))[1] for offset in range(days)
    ]
    ai_bucket = case(
        *[(AIAction.created_at < day_end, idx) for idx, day_end in enumerate(day_ends)],
        else_=days - 1,
    )
    ai_result = await db.execute(
        select(
            ai_bucket.label("day_idx"),
            func.count(AIAction.id),
            func.sum(case((AIAction.status == "failed", 1), else_=0)),
        )
        .where(
            AIAction.created_at >= start_datetime,
            AIAction.created_at < day_ends[-1],
        )
        .group_by(ai_bucket)
    )
    ai_by_date = {
        day_keys[int(row[0])]: {"total": int(row[1] or 0), "failed": int(row[2] or 0)}
        for row in ai_result
    }
    ai_action_total = sum(item["total"] for item in ai_by_date.values())
    ai_action_failed = sum(item["failed"] for item in ai_by_date.values())
    ai_success_rate = round(
        (ai_action_total - ai_action_failed) / max(ai_action_total, 1) * 100,
        1,
    )
    active_tenants = (
        await db.scalar(select(func.count(Tenant.id)).where(Tenant.status == "active")) or 0
    )
    active_subscriptions = (
        await db.scalar(select(func.count(Subscription.id)).where(Subscription.status == "active"))
        or 0
    )
    expiring_subscriptions = (
        await db.scalar(
            select(func.count(Subscription.id)).where(
                Subscription.status == "active",
                Subscription.current_period_end.isnot(None),
                Subscription.current_period_end <= now_naive + timedelta(days=7),
                Subscription.current_period_end >= now_naive,
            )
        )
        or 0
    )

    health_score = 100
    if not db_ok:
        health_score -= 50
    if device_total:
        health_score -= min(25, round(device_stale / device_total * 25))
    if ai_action_total:
        health_score -= min(25, round(ai_action_failed / ai_action_total * 25))
    health_score = max(0, health_score)
    status = "healthy" if health_score >= 85 else "warning" if health_score >= 60 else "critical"

    checks = [
        MonitoringCheck(
            key="database",
            name="数据库",
            status="normal" if db_ok else "critical",
            value="正常" if db_ok else "异常",
            detail="连接可用，统计查询响应正常" if db_ok else "数据库连接或查询失败",
        ),
        MonitoringCheck(
            key="devices",
            name="设备心跳",
            status="normal" if device_stale == 0 else "warning",
            value=f"{device_online}/{device_total} 在线",
            detail=f"{device_stale} 台超过 1 小时未上报，{device_errors} 台记录错误",
        ),
        MonitoringCheck(
            key="ai_actions",
            name="AI 任务",
            status="normal" if ai_action_failed == 0 else "warning",
            value=f"{ai_success_rate:.1f}% 成功",
            detail=f"统计期内 {ai_action_total} 个任务，失败 {ai_action_failed} 个",
        ),
        MonitoringCheck(
            key="subscriptions",
            name="订阅服务",
            status=(
                "warning" if expiring_subscriptions > 0 or active_subscriptions == 0 else "normal"
            ),
            value=f"{active_subscriptions} 个活跃",
            detail=(
                f"当前 {active_tenants} 个活跃租户，{expiring_subscriptions} 个订阅 7 天内到期"
            ),
        ),
    ]

    trend = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        key = day.isoformat()
        ai = ai_by_date.get(key, {})
        trend.append(
            MonitoringTrendItem(
                date=key,
                api_calls=requests_by_date.get(key, 0),
                ai_actions=ai.get("total", 0),
                ai_failures=ai.get("failed", 0),
            )
        )

    return MonitoringOverview(
        status=status,
        health_score=health_score,
        refreshed_at=now.isoformat(),
        range_days=days,
        request_total=request_total,
        today_requests=requests_by_date.get(today.isoformat(), 0),
        average_daily_requests=round(request_total / days, 1),
        active_tenants=active_tenants,
        device_total=device_total,
        device_online=device_online,
        device_stale=device_stale,
        device_errors=device_errors,
        ai_action_total=ai_action_total,
        ai_action_failed=ai_action_failed,
        ai_success_rate=ai_success_rate,
        checks=checks,
        trend=trend,
    )


# ────────────────────────────────────────────────────────────
# Dead Letter Queue 管理
# ────────────────────────────────────────────────────────────


class DeadLetterItem(BaseModel):
    id: str
    merchant_id: str
    merchant_name: str | None
    idempotency_key: str | None
    event_type: str
    error_message: str
    retry_count: int
    max_retries: int
    next_retry_at: str | None
    status: str
    created_at: str | None
    resolved_at: str | None


class DeadLetterListResponse(BaseModel):
    items: list[DeadLetterItem]
    total: int
    page: int
    page_size: int


@router.get("/dead-letters")
async def list_dead_letters(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(None, alias="status"),
    merchant_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> DeadLetterListResponse:
    """列出死信事件，支持状态与商户筛选 + 分页。"""
    from app.models.dead_letter import DeadLetterEvent

    filters: list = []
    if status_filter:
        filters.append(DeadLetterEvent.status == status_filter)
    if merchant_id:
        try:
            from uuid import UUID

            muid = UUID(merchant_id)
            filters.append(DeadLetterEvent.merchant_id == muid)
        except ValueError:
            pass

    total = await db.scalar(select(func.count(DeadLetterEvent.id)).where(*filters)) or 0

    query = (
        select(DeadLetterEvent)
        .where(*filters)
        .order_by(desc(DeadLetterEvent.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    events = result.scalars().all()

    # 批量加载商户名称
    merchant_ids = list({e.merchant_id for e in events})
    merchant_names: dict = {}
    if merchant_ids:
        m_result = await db.execute(select(Merchant).where(Merchant.id.in_(merchant_ids)))
        merchant_names = {m.id: m.name for m in m_result.scalars().all()}

    items = [
        DeadLetterItem(
            id=str(e.id),
            merchant_id=str(e.merchant_id),
            merchant_name=merchant_names.get(e.merchant_id),
            idempotency_key=e.idempotency_key,
            event_type=e.event_type,
            error_message=e.error_message,
            retry_count=e.retry_count,
            max_retries=e.max_retries,
            next_retry_at=e.next_retry_at.isoformat() if e.next_retry_at else None,
            status=e.status,
            created_at=e.created_at.isoformat() if e.created_at else None,
            resolved_at=e.resolved_at.isoformat() if e.resolved_at else None,
        )
        for e in events
    ]

    return DeadLetterListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/dead-letters/{dead_letter_id}/retry")
async def retry_dead_letter(
    dead_letter_id: str,
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_admin_permission(DEAD_LETTER_MANAGE)),
) -> dict:
    """立即重放一条死信事件并返回真实结果（不再只是改状态等消费者）。

    重放逻辑与 worker 定时扫描共用 app.services.offline_sync.replay_dead_letter：
    成功 → resolved；失败 → 计数+1、指数退避；超上限 → failed。
    """
    from uuid import UUID

    from app.models.dead_letter import DeadLetterEvent
    from app.services.offline_sync import replay_dead_letter

    try:
        dl_id = UUID(dead_letter_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的死信 ID") from None
    dead_letter = await db.get(DeadLetterEvent, dl_id)
    if not dead_letter:
        raise HTTPException(status_code=404, detail="死信事件不存在")

    outcome = await replay_dead_letter(db, dead_letter)
    await db.commit()
    return outcome


@router.post("/dead-letters/{dead_letter_id}/resolve")
async def resolve_dead_letter(
    dead_letter_id: str,
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_admin_permission(DEAD_LETTER_MANAGE)),
) -> dict:
    """将死信事件标记为已解决（人工豁免，不触发重放）。"""
    from uuid import UUID

    from app.core.timezone import utc_now
    from app.models.dead_letter import DeadLetterEvent

    try:
        dl_id = UUID(dead_letter_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的死信 ID") from None
    dead_letter = await db.get(DeadLetterEvent, dl_id)
    if not dead_letter:
        raise HTTPException(status_code=404, detail="死信事件不存在")

    dead_letter.status = "resolved"
    dead_letter.resolved_at = utc_now()
    await db.commit()

    return {"id": str(dead_letter.id), "status": dead_letter.status, "message": "已标记为已解决"}


# ────────────────────────────────────────────────────────────
# 设备故障告警
# ────────────────────────────────────────────────────────────


class DeviceFaultItem(BaseModel):
    device_id: str
    device_name: str
    device_type: str
    severity: str  # alert / warning
    type: str
    detail: str
    last_heartbeat: str | None


class DeviceFaultListResponse(BaseModel):
    items: list[DeviceFaultItem]
    total: int
    alert: int
    warning: int


@router.get("/devices/faults")
async def list_device_faults(
    severity: str | None = Query(None, alias="severity"),
    tenant_id: str | None = Query(None, alias="tenant_id"),
    db: AsyncSession = Depends(get_db),
) -> DeviceFaultListResponse:
    """获取设备故障列表，支持按严重程度和租户筛选。"""
    from uuid import UUID

    from app.services.device_monitor import detect_device_faults

    faults = await detect_device_faults(db)

    # 若指定租户筛选，只保留该租户下设备的故障
    if tenant_id:
        try:
            tid = UUID(tenant_id)
        except ValueError:
            tid = None
        if tid:
            # 批量查询该租户下的所有商户
            t_result = await db.execute(select(Merchant.id).where(Merchant.tenant_id == tid))
            merchant_ids = {row[0] for row in t_result.fetchall()}
            # 批量查询这些商户下的所有设备
            d_result = await db.execute(
                select(Device.id).where(Device.merchant_id.in_(merchant_ids))
            )
            device_ids = {str(row[0]) for row in d_result.fetchall()}
            faults = [f for f in faults if f["device_id"] in device_ids]

    # 按严重程度筛选
    if severity:
        faults = [f for f in faults if f["severity"] == severity]

    alert_count = sum(1 for f in faults if f["severity"] == "alert")
    warning_count = sum(1 for f in faults if f["severity"] == "warning")

    items = [
        DeviceFaultItem(
            device_id=f["device_id"],
            device_name=f["device_name"],
            device_type=f["device_type"],
            severity=f["severity"],
            type=f["type"],
            detail=f["detail"],
            last_heartbeat=f.get("last_heartbeat"),
        )
        for f in faults
    ]

    return DeviceFaultListResponse(
        items=items,
        total=len(items),
        alert=alert_count,
        warning=warning_count,
    )


@router.get("/food-safety/market-overview")
async def admin_food_safety_market_overview(
    days: int = Query(14, ge=1, le=90),
    _admin=Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """食安大屏转发（2026-10-24 修复）：admin-web 前端调 /api/admin/food-safety/market-overview，
    实现在 /api/v1/food-safety。BUG-01 后 /api/v1 端点要求商户 token + 市场/租户管理员
    角色，此处按 admin 鉴权直接复用聚合实现，保证运营台可达。
    """
    from app.routers.food_safety import build_market_overview_data

    return {"code": 0, "data": await build_market_overview_data(db, days)}


# ────────────────────────────────────────────────────────────
# 摊位管理 + 市场监管（2026-10-24 新模块：市场方运营台视角）
# ────────────────────────────────────────────────────────────


@router.get("/stalls")
async def list_stalls(
    _perm=Depends(require_admin_permission(TENANT_READ)),
    db: AsyncSession = Depends(get_db),
):
    """摊位（商户）聚合列表：商户 × 租户 × 套餐订阅 × AI 问数用量。

    市场方核心视角——按摊位管理，而非按租户。
    """
    from app.models.merchant import Merchant as _Merchant
    from app.models.saas import Plan as _Plan
    from app.models.saas import Subscription as _Sub
    from app.models.saas import Tenant as _Tenant
    from app.models.saas import UsageRecord as _Usage

    # B-10：业务日口径统一为 CST（与 core/quota.py、operations.py 一致），
    # 服务器为 UTC 时 _date.today() 与 CST 差 8 小时会跨日界错统 ai_ask_today。
    _today = cst_today().isoformat()
    ai_today = (
        select(_Usage.tenant_id, func.sum(_Usage.value))
        .where(_Usage.metric == "ai_ask", _Usage.recorded_date == _today)
        .group_by(_Usage.tenant_id)
    )
    ai_map: dict[uuid.UUID, int] = {
        row[0]: int(row[1] or 0) for row in (await db.execute(ai_today)).all()
    }

    rows = (
        await db.execute(
            select(_Merchant, _Tenant.name, _Plan.name, _Sub.status)
            .outerjoin(_Tenant, _Merchant.tenant_id == _Tenant.id)
            .outerjoin(
                _Sub,
                (_Sub.tenant_id == _Merchant.tenant_id)
                & (_Sub.status.in_(["trialing", "active", "past_due"])),
            )
            .outerjoin(_Plan, _Sub.plan_id == _Plan.id)
            .order_by(_Merchant.created_at.desc())
            .limit(200)
        )
    ).all()
    items = []
    for m, tname, pname, sstatus in rows:
        items.append(
            {
                "id": str(m.id),
                "name": m.name,
                "tenant_name": tname,
                "plan_name": pname,
                "subscription_status": sstatus,
                "ai_ask_today": ai_map.get(m.tenant_id, 0) if m.tenant_id else 0,
                "is_active": m.is_active if hasattr(m, "is_active") else True,
            }
        )
    return {"code": 0, "data": items}


@router.get("/market-ops/markets")
async def admin_list_markets(
    _perm=Depends(require_admin_permission(DASHBOARD_READ)),
    db: AsyncSession = Depends(get_db),
):
    """全平台市场列表 + 摊位计数（运营台视角，不做成员过滤）。"""
    from app.models.market import Market as _Market
    from app.models.market import MarketMerchant as _MM

    stall_count = select(_MM.market_id, func.count(_MM.id)).group_by(_MM.market_id)
    cnt_map: dict[uuid.UUID, int] = {
        row[0]: int(row[1] or 0) for row in (await db.execute(stall_count)).all()
    }

    rows = (await db.execute(select(_Market).order_by(_Market.created_at.desc()))).scalars().all()
    return {
        "code": 0,
        "data": [
            {
                "id": str(m.id),
                "name": m.name,
                "address": m.address,
                "stall_count": cnt_map.get(m.id, 0),
                "is_active": m.is_active,
            }
            for m in rows
        ],
    }


@router.get("/market-ops/inspections")
async def admin_list_inspections(
    market_id: str | None = None,
    _perm=Depends(require_admin_permission(DASHBOARD_READ)),
    db: AsyncSession = Depends(get_db),
):
    """巡检记录（全平台，倒序 100 条）。"""
    from app.models.market import MarketInspection as _MI

    q = select(_MI).order_by(_MI.created_at.desc()).limit(100)
    if market_id:
        try:
            mid = uuid.UUID(market_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="无效的市场 ID") from None
        q = select(_MI).where(_MI.market_id == mid).order_by(_MI.created_at.desc()).limit(100)
    rows = (await db.execute(q)).scalars().all()
    return {
        "code": 0,
        "data": [
            {
                "id": str(r.id),
                "market_id": str(r.market_id),
                "inspector": r.inspector,
                "inspection_type": r.inspection_type,
                "result": r.result,
                "notes": r.notes,
                "inspected_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.get("/market-ops/complaints")
async def admin_list_complaints(
    status: str | None = None,
    _perm=Depends(require_admin_permission(DASHBOARD_READ)),
    db: AsyncSession = Depends(get_db),
):
    """投诉工单（全平台，倒序 100 条，可按状态过滤）。"""
    from app.models.market import MarketComplaint as _MC

    q = select(_MC).order_by(_MC.created_at.desc()).limit(100)
    if status:
        q = select(_MC).where(_MC.status == status).order_by(_MC.created_at.desc()).limit(100)
    rows = (await db.execute(q)).scalars().all()
    return {
        "code": 0,
        "data": [
            {
                "id": str(r.id),
                "market_id": str(r.market_id),
                "complainant": r.complainant,
                "complaint_type": r.complaint_type,
                "description": r.description,
                "status": r.status,
                "resolution": r.resolution,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


class ComplaintResolveRequest(BaseModel):
    resolution: str = Field(min_length=1, max_length=500)


@router.put("/market-ops/complaints/{complaint_id}/resolve")
async def admin_resolve_complaint(
    complaint_id: str,
    body: ComplaintResolveRequest,
    request: Request,
    admin=Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_admin_permission(MARKET_OPS_WRITE)),
):
    """处理投诉工单：status→resolved + 处理意见，写审计。"""
    from app.models.market import MarketComplaint as _MC

    try:
        cid = uuid.UUID(complaint_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的工单 ID") from None

    row = (await db.execute(select(_MC).where(_MC.id == cid))).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="工单不存在")
    row.status = "resolved"
    row.resolution = body.resolution
    await log_action(
        db,
        admin_id=admin.id,
        admin_email=admin.email,
        action="market.complaint.resolve",
        resource_type="market_complaint",
        resource_id=str(cid),
        detail={"resolution": body.resolution},
        request=request,
    )
    await db.commit()
    return {"code": 0, "data": {"id": str(cid), "status": "resolved"}}


# ────────────────────────────────────────────────────────────
# 推送监控（2026-10-25 新模块：NotificationLog 下发流水运营视角）
# ────────────────────────────────────────────────────────────


@router.get("/notifications/stats")
async def notification_stats(
    _perm=Depends(require_admin_permission(DASHBOARD_READ)),
    db: AsyncSession = Depends(get_db),
):
    """推送下发健康度：近7日按状态/事件聚合 + 送达率。"""
    from app.models.push import NotificationLog as _NL

    since = utc_now() - timedelta(days=7)
    by_status_rows = (
        await db.execute(
            select(_NL.status, func.count(_NL.id))
            .where(_NL.created_at >= since)
            .group_by(_NL.status)
        )
    ).all()
    by_event_rows = (
        await db.execute(
            select(_NL.event_key, func.count(_NL.id))
            .where(_NL.created_at >= since)
            .group_by(_NL.event_key)
            .order_by(desc(func.count(_NL.id)))
            .limit(8)
        )
    ).all()

    sent = sum(c for st, c in by_status_rows if st == "sent")
    total = sum(c for _, c in by_status_rows)
    return {
        "code": 0,
        "data": {
            "window_days": 7,
            "total": total,
            "sent": sent,
            "delivery_rate": f"{(sent / total * 100):.1f}%" if total else "—",
            "by_status": {st: c for st, c in by_status_rows},
            "by_event": {k: c for k, c in by_event_rows},
        },
    }


@router.get("/notifications/logs")
async def notification_logs(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    _perm=Depends(require_admin_permission(DASHBOARD_READ)),
    db: AsyncSession = Depends(get_db),
):
    """推送下发流水（倒序，可按状态过滤）。"""
    from app.models.merchant import Merchant as _Merchant
    from app.models.push import NotificationLog as _NL

    q = (
        select(_NL, _Merchant.name)
        .outerjoin(_Merchant, _NL.merchant_id == _Merchant.id)
        .order_by(_NL.created_at.desc())
        .limit(limit)
    )
    if status:
        q = (
            select(_NL, _Merchant.name)
            .outerjoin(_Merchant, _NL.merchant_id == _Merchant.id)
            .where(_NL.status == status)
            .order_by(_NL.created_at.desc())
            .limit(limit)
        )
    rows = (await db.execute(q)).all()
    return {
        "code": 0,
        "data": [
            {
                "id": str(n.id),
                "merchant_name": mname,
                "event_key": n.event_key,
                "status": n.status,
                "detail": n.detail,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n, mname in rows
        ],
    }
