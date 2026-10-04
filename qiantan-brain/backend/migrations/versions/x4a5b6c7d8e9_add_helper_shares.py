"""add helper_shares table

Revision ID: x4a5b6c7d8e9
Revises: w3x7y9z1a5c7
Create Date: 2026-10-01

- helper_shares: 帮工日结分账（记录型，不动资金流；不写 expenses，
  与 labor 类费用不可双计）
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "x4a5b6c7d8e9"
down_revision: str | None = "w3x7y9z1a5c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "helper_shares",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column(
            "staff_id",
            sa.Uuid(),
            sa.ForeignKey("staff_members.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("staff_name", sa.String(50), nullable=False),
        sa.Column("share_date", sa.Date(), nullable=False),
        sa.Column("basis", sa.String(10), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        comment="帮工日结分账（记录型）：按固定额/流水比例给帮工记账供摊主对账；"
        "不产生费用/资金流水，与 expenses.labor 不可双计",
    )
    op.create_index("ix_helper_shares_merchant_id", "helper_shares", ["merchant_id"])
    op.create_index("ix_helper_shares_share_date", "helper_shares", ["share_date"])


def downgrade() -> None:
    op.drop_index("ix_helper_shares_share_date", table_name="helper_shares")
    op.drop_index("ix_helper_shares_merchant_id", table_name="helper_shares")
    op.drop_table("helper_shares")
