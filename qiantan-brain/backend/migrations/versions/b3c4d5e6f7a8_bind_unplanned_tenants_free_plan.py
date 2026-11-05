"""tenants: 未绑套餐租户兜底绑定 free 套餐

Revision ID: b3c4d5e6f7a8
Revises: a7b8c9d0e1f2
Create Date: 2026-10-31

BUG-12：check_quota 改为 fail-closed（limit<=0 一律判超限）后，plan_id=NULL
的租户（默认租户承载全部演示/存量商户）会被 QuotaCheck 入口 429。本迁移
保证 free 套餐存在并把它绑到所有未绑套餐的租户：

  1. free 套餐（固定 UUID 00000000-0000-0000-0000-000000000001，与
     scripts/seed_saas.py 的 PLAN_FREE_ID 一致）不存在时按 seed 同款参数创建；
  2. UPDATE tenants SET plan_id=<free> WHERE plan_id IS NULL（SQLAlchemy
     Core 表达式，占位符绑定，不拼 SQL 字符串）。

与 app/routers/auth.py 的 _bind_free_plan（登录时自愈）双保险：迁移管存量，
登录路径管增量。
"""

from collections.abc import Sequence
import uuid

import sqlalchemy as sa
from alembic import op


revision: str = "b3c4d5e6f7a8"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# sa.Uuid 列的绑定处理要求 uuid.UUID 对象（SQLite 落 CHAR(32) hex）。
_PLAN_FREE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def upgrade() -> None:
    bind = op.get_bind()
    plans = sa.table(
        "plans",
        sa.column("id", sa.Uuid),
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        sa.column("price_monthly", sa.Numeric),
        sa.column("price_yearly", sa.Numeric),
        sa.column("max_merchants", sa.Integer),
        sa.column("max_api_calls_monthly", sa.Integer),
        sa.column("max_storage_mb", sa.Integer),
        sa.column("features", sa.JSON),
        sa.column("is_public", sa.Boolean),
        sa.column("is_active", sa.Boolean),
        sa.column("sort_order", sa.Integer),
    )
    tenants = sa.table(
        "tenants",
        sa.column("id", sa.Uuid),
        sa.column("plan_id", sa.Uuid),
    )

    # 一、free 套餐不存在时按 seed_saas 同款参数创建（主键幂等）。
    plan_row = bind.execute(
        sa.select(plans.c.id).where(plans.c.id == _PLAN_FREE_ID)
    ).first()
    if plan_row is None:
        bind.execute(
            sa.insert(plans).values(
                id=_PLAN_FREE_ID,
                code="free",
                name="免费版",
                price_monthly=0,
                price_yearly=0,
                max_merchants=1,
                max_api_calls_monthly=1000,
                max_storage_mb=100,
                features='{"ai_advisor": false, "vision": false, "edge_device": false}',
                is_public=True,
                is_active=True,
                sort_order=0,
            )
        )

    # 二、未绑套餐的租户全部绑定 free（占位符绑定，非字符串拼接）。
    bind.execute(
        sa.update(tenants)
        .where(tenants.c.plan_id.is_(None))
        .values(plan_id=_PLAN_FREE_ID)
    )


def downgrade() -> None:
    # 数据回退：仅解除本迁移绑定的 plan_id（重新置 NULL），不删 free 套餐
    # （它可能已被订阅/门户引用）。注意：这会重新暴露 BUG-12 的 fail-open
    # 场景（无套餐租户），仅用于结构回退演示。
    bind = op.get_bind()
    tenants = sa.table(
        "tenants",
        sa.column("id", sa.Uuid),
        sa.column("plan_id", sa.Uuid),
    )
    bind.execute(
        sa.update(tenants)
        .where(tenants.c.plan_id == _PLAN_FREE_ID)
        .values(plan_id=None)
    )
