"""配额检查与用量记录工具。

功能：
  - check_quota: 检查租户某指标是否超出套餐配额
  - record_usage: 记录用量（累加到当天）— 单条原子 UPSERT，无并发丢失更新
  - get_current_usage: 获取当前月份的累计用量
  - get_quota_limit: 从租户的套餐中获取配额上限
  - get_usage_trend: 获取最近 N 天的用量趋势
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import cst_date_of_utc_naive, cst_month_bounds_utc, cst_today
from app.models.merchant import Merchant
from app.models.saas import Plan, Tenant, UsageRecord


logger = logging.getLogger(__name__)


async def get_tenant_plan(db: AsyncSession, tenant_id: uuid.UUID) -> Plan | None:
    """获取租户当前套餐。"""
    tenant = await db.get(Tenant, tenant_id)
    if tenant is None or tenant.plan_id is None:
        return None
    return await db.get(Plan, tenant.plan_id)


async def get_quota_limit(db: AsyncSession, tenant_id: uuid.UUID, metric: str) -> int:
    """获取租户某指标的配额上限。"""
    plan = await get_tenant_plan(db, tenant_id)
    if plan is None:
        return 0
    features = plan.features if isinstance(plan.features, dict) else {}
    ai_ask_override = features.get("max_ai_asks_monthly")
    if ai_ask_override is None:
        ai_ask_override = features.get("ai_ask_limit")
    if isinstance(ai_ask_override, (int, float)) and not isinstance(ai_ask_override, bool):
        ai_ask_limit = max(0, int(ai_ask_override))
    else:
        ai_ask_limit = plan.max_api_calls_monthly
    limits = {
        "api_calls": plan.max_api_calls_monthly,
        "storage_mb": plan.max_storage_mb,
        "merchant_count": plan.max_merchants,
        "ai_ask": ai_ask_limit,
    }
    return limits.get(metric, 0)


async def get_current_usage(db: AsyncSession, tenant_id: uuid.UUID, metric: str) -> int:
    """获取当前 CST 业务月的累计用量（merchant_count 取实时在册商户数）。

    A2-06：``recorded_date`` 是 ``YYYY-MM-DD`` 形式的 CST 业务日字符串，
    月界按 ``cst_month_bounds_utc`` 换算回 CST 业务日字符串范围
    ``[月初, 次月初)``，避免 UTC 自然月与业务月相差 8 小时（CST 月初/月末
    用量被计入错误计费周期）。字符串日期格式与存量数据完全兼容。
    """
    if metric == "merchant_count":
        result = await db.execute(
            select(func.count(Merchant.id)).where(Merchant.tenant_id == tenant_id)
        )
        return int(result.scalar() or 0)

    today = cst_today()
    month_start_utc, next_month_start_utc = cst_month_bounds_utc(today.year, today.month)
    start_str = cst_date_of_utc_naive(month_start_utc).isoformat()
    end_str = cst_date_of_utc_naive(next_month_start_utc).isoformat()

    result = await db.execute(
        select(func.coalesce(func.sum(UsageRecord.value), 0)).where(
            UsageRecord.tenant_id == tenant_id,
            UsageRecord.metric == metric,
            UsageRecord.recorded_date >= start_str,
            UsageRecord.recorded_date < end_str,
        )
    )
    return int(result.scalar() or 0)


async def check_quota(db: AsyncSession, tenant_id: uuid.UUID, metric: str) -> dict[str, Any]:
    """检查租户是否超出配额。

    返回: {exceeded, current, limit, remaining, metric}
    """
    current = await get_current_usage(db, tenant_id, metric)
    limit = await get_quota_limit(db, tenant_id, metric)
    remaining = max(0, limit - current)
    # BUG-12：fail-closed —— limit<=0（租户未绑套餐 / 未知指标）一律判超限。
    # 原 `limit > 0 else False` 让无套餐租户的配额检查恒放行（portal 显示
    # 0 上限却可无限使用）。租户创建与存量数据均已兜底绑定 free 套餐
    # （auth._get_or_create_default_tenant / 迁移 b3c4d5e6f7a8），
    # 正常路径不会再落到 limit=0。
    exceeded = current >= limit

    return {
        "metric": metric,
        "current": current,
        "limit": limit,
        "remaining": remaining,
        "exceeded": exceeded,
    }


async def record_usage(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    metric: str,
    value: int = 1,
    *,
    commit: bool = True,
) -> None:
    """记录用量（累加到当天，不存在则创建）。

    用单条原子 UPSERT 在数据库侧完成读-改-写累加：

        INSERT INTO usage_records (...) VALUES (...)
        ON CONFLICT (tenant_id, metric, recorded_date) DO UPDATE
        SET value = usage_records.value + excluded.value

    消除并发丢失更新：旧实现是应用层 ``record.value += value``
    （无锁读-算-写），IntegrityError 重试只覆盖插入竞态，
    20 并发协程实测最终 value=1（期望 20），生产双副本下计量漏计。
    PG 与 SQLite 方言均支持 ON CONFLICT DO UPDATE，按会话绑定
    方言选择对应 insert 构造。

    取舍：UPSERT 后唯一约束插入竞态不再可能发生，故移除原重试循环
    与 max_retries 参数（全仓调用方均为 4 参内调用，无人传该参数；
    FK 违例等其他 IntegrityError 语义不变，直接向上传播）。
    """
    # A2-06：业务日界统一走 CST（字符串日期格式 'YYYY-MM-DD' 不变）。
    today = cst_today().isoformat()

    upsert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = upsert(UsageRecord).values(
        tenant_id=tenant_id,
        metric=metric,
        recorded_date=today,
        value=value,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["tenant_id", "metric", "recorded_date"],
        set_={"value": UsageRecord.value + stmt.excluded.value},
    )
    await db.execute(stmt)
    if commit:
        await db.commit()
    else:
        await db.flush()


async def get_usage_trend(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    metric: str,
    days: int = 30,
) -> list[dict[str, Any]]:
    """获取最近 N 天的用量趋势。"""
    # A2-06：趋势起止日按 CST 业务日（date，字符串日期格式不变）。
    end_date = cst_today()
    start_date = end_date - timedelta(days=days)

    result = await db.execute(
        select(UsageRecord.recorded_date, UsageRecord.value).where(
            UsageRecord.tenant_id == tenant_id,
            UsageRecord.metric == metric,
            UsageRecord.recorded_date >= start_date.strftime("%Y-%m-%d"),
            UsageRecord.recorded_date <= end_date.strftime("%Y-%m-%d"),
        )
    )
    rows = result.fetchall()

    # 填充缺失的日期
    date_map = {row[0]: row[1] for row in rows}
    trend = []
    current_date = start_date
    while current_date <= end_date:
        date_str = current_date.strftime("%Y-%m-%d")
        trend.append(
            {
                "date": date_str,
                "value": date_map.get(date_str, 0),
            }
        )
        current_date += timedelta(days=1)

    return trend


async def get_all_quotas(db: AsyncSession, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """获取租户所有指标的配额状态。"""
    metrics = ["api_calls", "storage_mb", "merchant_count"]
    results = []
    for metric in metrics:
        quota_info = await check_quota(db, tenant_id, metric)
        results.append(quota_info)
    return results
