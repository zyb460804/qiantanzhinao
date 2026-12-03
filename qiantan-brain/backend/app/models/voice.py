"""Voice log model."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class VoiceLog(Base):
    __tablename__ = "voice_logs"
    __table_args__ = (
        # A2-01：日报语音数 / 语音流水按 merchant_id + created_at 窗口查询。
        sa.Index("ix_voice_logs_merchant_created_at", "merchant_id", "created_at"),
        {"comment": "语音记账日志：原始语音地址、ASR 文本、解析出的事件与确认状态"},
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    audio_url: Mapped[str | None] = mapped_column(sa.String(500))
    asr_text: Mapped[str] = mapped_column(sa.Text, default="")
    parsed_event: Mapped[dict | None] = mapped_column(sa.JSON)
    status: Mapped[str] = mapped_column(
        sa.String(20), default="pending"
    )  # pending, parsed, confirmed, voided；question=问数统计行（不进记账流）
    # 语音问经营（2026-11）：意图冗余标记 ledger=记账 / question=问数，
    # 问数行不进 pending→confirmed 记账生命周期，仅作问数频次统计。
    intent_flag: Mapped[str | None] = mapped_column(sa.String(10))
    correction_count: Mapped[int] = mapped_column(sa.Integer, default=0)
    # --- 离线同步客户端幂等键 ---
    client_id: Mapped[str | None] = mapped_column(sa.String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, server_default=sa.func.now())
