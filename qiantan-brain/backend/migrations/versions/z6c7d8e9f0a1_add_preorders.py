"""add preorders table

Revision ID: z6c7d8e9f0a1
Revises: y5b6c7d8e9f0
Create Date: 2026-10-30

- preorders: 预订留货单（微信群「给我留两斤」结构化落库；记录型，
  不扣库存不动资金，核销后走正常 POS 开单）
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "z6c7d8e9f0a1"
down_revision: str | None = "y5b6c7d8e9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "preorders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("customer_name", sa.String(50), nullable=False),
        sa.Column("phone", sa.String(20), nullable=True),
        sa.Column(
            "sku_id",
            sa.Uuid(),
            sa.ForeignKey("product_skus.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("item_name", sa.String(50), nullable=False),
        sa.Column("quantity", sa.Numeric(12, 2), nullable=False),
        sa.Column("unit", sa.String(10), nullable=False, server_default="斤"),
        sa.Column("price", sa.Numeric(10, 2), nullable=True),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("pickup_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(15), nullable=False, server_default="pending"),
        sa.Column("fulfilled_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        comment="预订留货单：微信群预订的结构化记录，核销走 POS 开单，"
        "不直接扣库存/资金",
    )
    op.create_index("ix_preorders_merchant_id", "preorders", ["merchant_id"])
    op.create_index("ix_preorders_pickup_date", "preorders", ["pickup_date"])
    op.create_index("ix_preorders_merchant_status", "preorders", ["merchant_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_preorders_merchant_status", table_name="preorders")
    op.drop_index("ix_preorders_pickup_date", table_name="preorders")
    op.drop_index("ix_preorders_merchant_id", table_name="preorders")
    op.drop_table("preorders")
