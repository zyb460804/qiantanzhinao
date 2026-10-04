"""帮工日结分账模型（记录型）。

口径说明（重要 —— 防双计）：
  HelperShare 是「记账/对账」性质的帮工分成记录：日结时按固定额（fixed）
  或当日流水比例（percent）给帮工记一笔分成，供摊主在日结单上对账。
  它**不产生任何费用或资金流水**：
  - 不写 expenses 表 —— 人工成本口径已由 Expense(category="labor") 覆盖，
    月报/利润计算也不读取本表；若把同一笔分成再录成 Expense(labor) 会导致
    人工成本双计，二选一，不可两边都记；
  - 不动支付/应付/赊账等资金流表，纯记录，供 GET /shares 与
    GET /pos/daily-settlement/{date} 附加只读合计（helper_shares_total /
    helper_shares_count）回显，不参与 diff/利润任何计算。
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class HelperShare(Base):
    """帮工日结分账记录 — 固定额或流水比例分成（记录型，不动资金流）。"""

    __tablename__ = "helper_shares"
    __table_args__ = {
        "comment": (
            "帮工日结分账（记录型）：按固定额/流水比例给帮工记账供摊主对账；"
            "不产生费用/资金流水，与 expenses.labor 不可双计"
        )
    }

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False, index=True
    )
    # 可关联到员工档案（帮工常为临时工未建档，故 nullable，仅存名字快照）；
    # 员工被删时置空保留记录（与 sensitive_operations.staff_id 同口径）。
    staff_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("staff_members.id", ondelete="SET NULL")
    )
    staff_name: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    share_date: Mapped[date] = mapped_column(sa.Date, nullable=False, index=True)
    # fixed=固定额；percent=当日流水比例（amount 为百分数数值，如 10 表示 10%）
    basis: Mapped[str] = mapped_column(sa.String(10), nullable=False)
    amount: Mapped[Decimal] = mapped_column(sa.Numeric(12, 2), nullable=False)
    note: Mapped[str | None] = mapped_column(sa.String(200))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
