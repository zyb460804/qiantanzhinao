"""预订留货单模型 — 微信群「给我留两斤」的结构化落库。

摊主代录熟客预订（商品/数量/取货日），次日到摊后一键核销转收银。
纯记录型：不扣库存、不动资金流（核销后走正常 POS 开单流程）。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import Date, DateTime, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Preorder(Base):
    """预订留货单：pending → fulfilled / cancelled / expired。

    产品决策（2026-10-30）：逾期不自动过期，摊主人工核销/取消；expired 由摊主
    显式调用 POST /api/v1/ops/preorders/expire-overdue 批量写入（B-09），不做
    worker 自动扫描，避免推翻「后端不改状态」的既有产品口径。
    """

    __tablename__ = "preorders"

    STATUS_PENDING = "pending"
    STATUS_FULFILLED = "fulfilled"
    STATUS_CANCELLED = "cancelled"
    STATUS_EXPIRED = "expired"

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    customer_name: Mapped[str] = mapped_column(String(50), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(20))
    # sku_id 可空：群里常出现「留一把小葱」这类目录外临时品
    sku_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("product_skus.id", ondelete="SET NULL"), nullable=True
    )
    item_name: Mapped[str] = mapped_column(String(50), nullable=False)  # 商品快照名
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    unit: Mapped[str] = mapped_column(String(10), nullable=False, default="斤")
    # 约定单价可空 = 到摊按当日牌价结算
    price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    note: Mapped[str | None] = mapped_column(String(200))
    pickup_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(15), nullable=False, default=STATUS_PENDING)
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=sa.func.now(), nullable=False
    )

    __table_args__ = (
        sa.Index("ix_preorders_merchant_id", "merchant_id"),
        sa.Index("ix_preorders_pickup_date", "pickup_date"),
        sa.Index("ix_preorders_merchant_status", "merchant_id", "status"),
        {"comment": "预订留货单：微信群预订的结构化记录，核销走 POS 开单，不直接扣库存/资金"},
    )
