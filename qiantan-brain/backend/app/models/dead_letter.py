"""Dead letter queue model — persisted failed sync events for retry and diagnosis."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DeadLetterEvent(Base):
    """A sync event that failed and requires operator attention or retry."""

    __tablename__ = "dead_letter_events"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(sa.String(64))
    event_type: Mapped[str] = mapped_column(sa.String(30), nullable=False)
    # purchase / sale / waste / stocktake
    # BUG-48：改用跨方言 sa.JSON —— 原 postgresql.JSON 是 PG 方言类型，
    # 在 SQLite 上建列类型名同为 JSON 但走 NUMERIC affinity，纯数字 payload
    # 会被转数值导致读回 json.loads 报错；generic JSON 双方言行为一致。
    payload: Mapped[dict] = mapped_column(sa.JSON, nullable=False)
    error_message: Mapped[str] = mapped_column(sa.Text, nullable=False)
    retry_count: Mapped[int] = mapped_column(sa.Integer, default=0)
    max_retries: Mapped[int] = mapped_column(sa.Integer, default=3)
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    status: Mapped[str] = mapped_column(sa.String(20), default="pending")
    # pending / retrying / permanent_failure / resolved
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    # 对齐 m4b5c6d7e8f9 建库迁移已建的索引（ORM 未声明导致 alembic 漂移），
    # 补声明而非删索引：保住按商户/按状态的死信查询性能。
    __table_args__ = (
        sa.Index("ix_dead_letter_events_merchant_id", "merchant_id"),
        sa.Index("ix_dead_letter_events_status", "status"),
        {"comment": "同步死信队列：处理失败的离线事件，按重试策略自动重试或人工处理"},
    )
