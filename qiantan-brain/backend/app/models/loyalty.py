"""熟客集点卡模型 — 识别熟客之后的营销闭环（ICEPOS 积分规则 / yshop 积分兑换同源）。

身份口径：与赊账 ledger / 熟客雷达同源，customer_name 粒度（无会员注册体系）。

- LoyaltyLedger: 每商户每熟客一行当前点数余额。余额由 earn/redeem 流水驱动，
  本表只存聚合值与 updated_at（merchant_id, customer_name 联合唯一）。
- LoyaltyEvent: 点数流水（earn 收款累点 / redeem 用点抵扣 / expiry 过期清零），
  (merchant_id, order_id, kind) 唯一 —— 同一订单同种动作幂等，重试不重复记账。

点为商户内虚拟资产：不入 payments / customer_receivables，不进现金对账四流
恒等式（日结口径完全不受影响）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class LoyaltyLedger(Base):
    """熟客集点余额（每商户每熟客一行，聚合值随流水同步更新）。"""

    __tablename__ = "loyalty_ledger"
    __table_args__ = (
        sa.UniqueConstraint("merchant_id", "customer_name", name="uq_loyalty_ledger_per_merchant"),
        sa.Index("ix_loyalty_ledger_merchant_id", "merchant_id"),
        sa.Index("ix_loyalty_ledger_merchant_points", "merchant_id", "points"),
        {"comment": "熟客集点余额：customer_name 粒度的当前点数（与赊账/熟客雷达同源身份）"},
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    customer_name: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    points: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now()
    )


class LoyaltyEvent(Base):
    """集点流水 — earn(收款累点) / redeem(用点抵扣) / expiry(过期清零)。

    (merchant_id, order_id, kind) 唯一：一笔订单至多 earn 一次、redeem 一次；
    order_id 为 NULL 的行（如 expiry）不受约束（PG/SQLite 均视 NULL 互不相等）。
    """

    __tablename__ = "loyalty_events"
    __table_args__ = (
        sa.UniqueConstraint(
            "merchant_id", "order_id", "kind", name="uq_loyalty_event_per_order_kind"
        ),
        sa.CheckConstraint(
            "kind IN ('earn','redeem','expiry')",
            name="ck_loyalty_event_kind",
        ),
        sa.Index("ix_loyalty_events_merchant_id", "merchant_id"),
        sa.Index("ix_loyalty_events_merchant_customer", "merchant_id", "customer_name"),
        {"comment": "熟客集点流水：收款累点/用点抵扣/过期清零，按订单幂等"},
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False
    )
    customer_name: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    order_id: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid)
    delta: Mapped[int] = mapped_column(sa.Integer, nullable=False)  # earn 正 / redeem 负
    balance_after: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    kind: Mapped[str] = mapped_column(sa.String(10), nullable=False)  # earn / redeem / expiry
    note: Mapped[str | None] = mapped_column(sa.String(200))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
