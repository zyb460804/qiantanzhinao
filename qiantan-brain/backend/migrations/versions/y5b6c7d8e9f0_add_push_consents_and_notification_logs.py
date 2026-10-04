"""add push_consents and notification_logs

Revision ID: y5b6c7d8e9f0
Revises: x8f2c7a4d6e1
Create Date: 2026-10-01

- push_consents: 订阅消息授权账本（一次性订阅=一次发送配额，
  允许一次 +1、下发成功 -1，微信平台一次性订阅消息机制，PRD NG1/R2）
- notification_logs: 下发/跳过流水；P1-2 频控（同事件 24h 去重 +
  单商户日上限 ≤2）查本表 status='sent' 行
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "y5b6c7d8e9f0"
down_revision: str | None = "x8f2c7a4d6e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "push_consents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("template_key", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("quota_remaining", sa.Integer(), nullable=False),
        sa.Column("last_subscribed_at", sa.DateTime(), nullable=True),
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
            "merchant_id", "template_key", name="uq_push_consent_merchant_template"
        ),
        comment="订阅消息授权账本：一次性订阅=一次发送配额，允许一次 +1、"
        "下发成功 -1（微信平台一次性订阅消息机制，PRD NG1/R2）",
    )
    op.create_index("ix_push_consents_merchant_id", "push_consents", ["merchant_id"])

    op.create_table(
        "notification_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("event_key", sa.String(120), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        comment="订阅消息下发流水：sent/skipped_no_quota/skipped_disabled/failed；"
        "24h 同事件去重与单商户日上限（P1-2）均查本表 status='sent' 行",
    )
    op.create_index("ix_notification_logs_merchant_id", "notification_logs", ["merchant_id"])
    op.create_index("ix_notification_logs_event_key", "notification_logs", ["event_key"])
    op.create_index("ix_notification_logs_created_at", "notification_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_notification_logs_created_at", table_name="notification_logs")
    op.drop_index("ix_notification_logs_event_key", table_name="notification_logs")
    op.drop_index("ix_notification_logs_merchant_id", table_name="notification_logs")
    op.drop_table("notification_logs")
    op.drop_index("ix_push_consents_merchant_id", table_name="push_consents")
    op.drop_table("push_consents")
