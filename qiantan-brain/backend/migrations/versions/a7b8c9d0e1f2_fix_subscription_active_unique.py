"""subscriptions: 全状态唯一约束改为活跃态部分唯一索引

Revision ID: a7b8c9d0e1f2
Revises: z6c7d8e9f0a1
Create Date: 2026-10-31

BUG-03：F7 修复只在 ORM 模型侧（app/models/saas.py
Subscription.__table_args__）把 UNIQUE(tenant_id, status) 换成部分唯一
索引 uq_one_active_sub（仅 trialing/active/past_due 行强制 tenant_id
唯一，canceled/expired 不占坑，支持「取消→重订→再取消」业务流），但没有
迁移跟随 —— 迁移库仍是基线 h9c0d1e2f3a4 的整列唯一约束
uq_subscription_per_tenant_status：同租户连插两条 canceled 订阅直接
IntegrityError→500，与 create_all 库行为分叉。

本迁移对齐两条建表路径：
  1. 存量去重：同租户活跃窗口（trialing/active/past_due）仅保留最新一条
    （created_at DESC, id DESC tie-break，与 s1d2e3f4a6b7 同策略），
    其余置 canceled —— 直接建部分唯一索引会失败；
  2. 删除旧约束 uq_subscription_per_tenant_status（反射检查，已删则跳过）；
  3. 建部分唯一索引 uq_one_active_sub，WHERE 谓词与模型一字不差。

去重用 SQLAlchemy Core 表达式（占位符绑定），不拼任何 SQL 字符串。

downgrade 可逆：drop 索引、重建旧约束。被去重置 canceled 的行不恢复
（重复行本身是脏数据）。注意：若 downgrade 时存量已有多条 canceled，
旧约束会拒绝 —— 旧约束本身就是被废弃的口径，仅保证结构可回退。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "a7b8c9d0e1f2"
down_revision: str | None = "z6c7d8e9f0a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_CONSTRAINT = "uq_subscription_per_tenant_status"
_ACTIVE_INDEX = "uq_one_active_sub"

# 轻量表投影（无 ORM 模型依赖，方言无关）。
_subscriptions = sa.table(
    "subscriptions",
    sa.column("id", sa.Uuid),
    sa.column("tenant_id", sa.Uuid),
    sa.column("status", sa.String),
    sa.column("created_at", sa.DateTime),
    sa.column("canceled_at", sa.DateTime),
)


def _has_unique_constraint(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(uc.get("name") == name for uc in insp.get_unique_constraints(table))


def _has_index(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(ix.get("name") == name for ix in insp.get_indexes(table))


def upgrade() -> None:
    # 一、存量去重：同租户活跃窗口仅保留最新一条，其余取消（占位符绑定）。
    bind = op.get_bind()
    stale_ids = []
    seen_tenants: set[str] = set()
    rows = bind.execute(
        sa.select(_subscriptions.c.id, _subscriptions.c.tenant_id)
        .where(_subscriptions.c.status.in_(("trialing", "active", "past_due")))
        .order_by(
            _subscriptions.c.tenant_id.asc(),
            _subscriptions.c.created_at.desc(),
            _subscriptions.c.id.desc(),
        )
    ).all()
    for row_id, tenant_id in rows:
        if tenant_id in seen_tenants:
            stale_ids.append(row_id)
        else:
            seen_tenants.add(tenant_id)
    for row_id in stale_ids:
        bind.execute(
            sa.update(_subscriptions)
            .where(_subscriptions.c.id == row_id)
            .values(status="canceled", canceled_at=sa.func.now())
        )

    # 二、删旧的全状态唯一约束；三、建活跃态部分唯一索引（与模型一字不差）。
    if _has_unique_constraint("subscriptions", _OLD_CONSTRAINT):
        with op.batch_alter_table("subscriptions") as batch_op:
            batch_op.drop_constraint(_OLD_CONSTRAINT, type_="unique")
    if not _has_index("subscriptions", _ACTIVE_INDEX):
        op.create_index(
            _ACTIVE_INDEX,
            "subscriptions",
            ["tenant_id"],
            unique=True,
            sqlite_where=sa.text("status IN ('trialing', 'active', 'past_due')"),
            postgresql_where=sa.text("status IN ('trialing', 'active', 'past_due')"),
        )


def downgrade() -> None:
    if _has_index("subscriptions", _ACTIVE_INDEX):
        op.drop_index(_ACTIVE_INDEX, table_name="subscriptions")
    if not _has_unique_constraint("subscriptions", _OLD_CONSTRAINT):
        with op.batch_alter_table("subscriptions") as batch_op:
            batch_op.create_unique_constraint(_OLD_CONSTRAINT, ["tenant_id", "status"])
