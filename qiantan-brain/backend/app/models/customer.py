"""顾客扫码点单模型 — 摊位点单码（顾客扫码选单 + 摊主确认收款）。

- CustomerStallCode: 每个摊位一张顾客点单二维码的码值登记。
  码值随机生成（12 位 URL 安全字符），可停用/轮换：轮换即旧行 is_active=False
  + 生成新行，旧码立即失效，防止旧海报被滥用。

只有码表，没有顾客账号——顾客侧全程免登录（匿名浏览 + 提交待确认单）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CustomerStallCode(Base):
    """摊位顾客点单码（普通链接二维码承载的码值）。"""

    __tablename__ = "customer_stall_codes"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    # 码值：公开可见（印在摊位海报），仅作入口定位不作鉴权凭证；
    # 唯一索引保证扫码直达唯一摊位。
    code: Mapped[str] = mapped_column(sa.String(32), nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(sa.Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )

    __table_args__ = (
        sa.Index("ix_customer_stall_codes_merchant_active", "merchant_id", "is_active"),
        {"comment": "摊位顾客点单码：扫码选单入口码值，可停用/轮换"},
    )
