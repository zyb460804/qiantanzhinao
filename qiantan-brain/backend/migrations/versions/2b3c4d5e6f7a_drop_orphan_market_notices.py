"""删除孤儿表 market_notices（BUG-46）

Revision ID: 2b3c4d5e6f7a
Revises: 1b2c3d4e5f6a
Create Date: 2026-10-31

BUG-46：market_notices 由迁移 c4d5e6f7a8b9 创建并持续维护（n5c6d7e8f9a0
还做过对齐），但对应模型 MarketNotice 已从 app/models 删除——模型侧
create_all 不会建它，迁移基线与模型永久漂移，未来 autogenerate 反复产生
drop_table 噪音。已核实：grep app/ 无任何 MarketNotice 引用，dev 库表
0 行（死表）。本迁移按反射检查删除该表（已删则跳过，幂等）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "2b3c4d5e6f7a"
down_revision: str | None = "1b2c3d4e5f6a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _table_exists(name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(name)


def upgrade() -> None:
    if _table_exists("market_notices"):
        op.drop_table("market_notices")


def downgrade() -> None:
    # 结构回退：按 c4d5e6f7a8b9 的原始 DDL 逐字重建（模型已无对应类，
    # 仅为迁移链可逆性保留）。
    if not _table_exists("market_notices"):
        op.create_table(
            "market_notices",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("market_id", sa.Uuid(), sa.ForeignKey("markets.id"), nullable=False),
            sa.Column("title", sa.String(100), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("notice_type", sa.String(20), nullable=False, server_default="info"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.sql.true()),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("id"),
        )
