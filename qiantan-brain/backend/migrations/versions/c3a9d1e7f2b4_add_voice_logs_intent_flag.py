"""add voice_logs.intent_flag

Revision ID: c3a9d1e7f2b4
Revises: c8d9e0f1a2b3
Create Date: 2026-11-03

语音问经营（记一笔页「问经营」模式）：voice_logs 加可空 intent_flag 冗余
标记（ledger=记账 / question=问数），问数频次按 intent_flag='question' 统计。
问数行 status='question'，不进 pending→parsed→confirmed 记账生命周期
（不产生确认卡/库存/费用/往来账流水）。既有行全部为 NULL，语义等同 ledger。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "c3a9d1e7f2b4"
down_revision: str | None = "c8d9e0f1a2b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "voice_logs",
        sa.Column("intent_flag", sa.String(10), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("voice_logs", "intent_flag")
