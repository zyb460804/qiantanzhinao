"""add loyalty ledger and loyalty events

Revision ID: m3n4p5q6r7s8
Revises: b7d3e9f1a4c6
Create Date: 2026-11-04

（2026-11-04 修：原文件误用已占用的 revision id a7b8c9d0e1f2（10-31
fix_subscription_active_unique 在用），且错把父级认成 z6c7d8e9f0a1——
真实链头是 b7d3e9f1a4c6（customer_order）。改 id 并重挂父级，修复
alembic「Revision present more than once」整体不可用 + 4 个迁移对齐
测试 error。）

- loyalty_ledger: 熟客集点余额（customer_name 粒度，与赊账/熟客雷达同源身份，
  merchant_id + customer_name 联合唯一）
- loyalty_events: 集点流水（earn/redeem/expiry），(merchant_id, order_id, kind)
  唯一保证同一订单同种动作幂等

点为商户内虚拟资产，不入现金对账（日结口径不变）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "m3n4p5q6r7s8"
down_revision: str | None = "b7d3e9f1a4c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "loyalty_ledger",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("customer_name", sa.String(50), nullable=False),
        sa.Column("points", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "merchant_id", "customer_name", name="uq_loyalty_ledger_per_merchant"
        ),
        comment="熟客集点余额：customer_name 粒度的当前点数（与赊账/熟客雷达同源身份）",
    )
    op.create_index(
        "ix_loyalty_ledger_merchant_id", "loyalty_ledger", ["merchant_id"]
    )
    op.create_index(
        "ix_loyalty_ledger_merchant_points",
        "loyalty_ledger",
        ["merchant_id", "points"],
    )

    op.create_table(
        "loyalty_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("customer_name", sa.String(50), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("balance_after", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "merchant_id", "order_id", "kind", name="uq_loyalty_event_per_order_kind"
        ),
        sa.CheckConstraint(
            "kind IN ('earn','redeem','expiry')",
            name="ck_loyalty_event_kind",
        ),
        comment="熟客集点流水：收款累点/用点抵扣/过期清零，按订单幂等",
    )
    op.create_index(
        "ix_loyalty_events_merchant_id", "loyalty_events", ["merchant_id"]
    )
    op.create_index(
        "ix_loyalty_events_merchant_customer",
        "loyalty_events",
        ["merchant_id", "customer_name"],
    )


def downgrade() -> None:
    op.drop_index("ix_loyalty_events_merchant_customer", table_name="loyalty_events")
    op.drop_index("ix_loyalty_events_merchant_id", table_name="loyalty_events")
    op.drop_table("loyalty_events")
    op.drop_index("ix_loyalty_ledger_merchant_points", table_name="loyalty_ledger")
    op.drop_index("ix_loyalty_ledger_merchant_id", table_name="loyalty_ledger")
    op.drop_table("loyalty_ledger")
