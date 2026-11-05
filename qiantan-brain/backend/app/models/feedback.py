"""Merchant feedback model."""

import uuid as _uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import utc_now
from app.database import Base


class MerchantFeedback(Base):
    """Store user feedback from the "我的" page."""

    __tablename__ = "merchant_feedback"
    __table_args__ = {
        "extend_existing": True,
        "comment": "商户反馈：小程序「我的」页提交的意见与问题",
    }

    id: Mapped[_uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=_uuid.uuid4)
    merchant_id: Mapped[_uuid.UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("merchants.id"),
        nullable=False,
        index=True,
    )
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    page: Mapped[str | None] = mapped_column(sa.String(100), nullable=True)
    app_version: Mapped[str | None] = mapped_column(sa.String(20), nullable=True)
    # BUG-44：naive UTC（全仓时间口径），原 default=datetime.now 为本地时区；
    # DB 侧 DDL 默认值由迁移 0a1b2c3d4e5f 改为 CURRENT_TIMESTAMP。
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utc_now, server_default=sa.func.now()
    )
