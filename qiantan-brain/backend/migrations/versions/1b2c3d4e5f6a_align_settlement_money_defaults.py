"""daily_settlements 金额列补 DDL 默认值 0（BUG-45）

Revision ID: 1b2c3d4e5f6a
Revises: 0a1b2c3d4e5f
Create Date: 2026-10-31

BUG-45：daily_settlements 的 total_sales/total_payments/cash_amount/
credit_amount/diff_amount 五列在迁移库 NOT NULL 无 DDL 默认，而
wechat/alipay/card_amount（增量迁移补的）有 DEFAULT '0'；模型侧原本只有
Python 端 default，create_all 库同样无 DDL 默认——绕过 ORM 的 INSERT 在
两条建表路径上对同一组列的必填性不同。

本迁移给五列补 DEFAULT '0'；模型侧（app/models/pos.py DailySettlement）
已统一补 server_default="0"，两条建表路径自此对称。price_displays.
current_price 的模型/迁移漂移一并由模型 server_default 对齐（迁移库本就
有 DEFAULT '0'，无需 DDL 变更）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "1b2c3d4e5f6a"
down_revision: str | None = "0a1b2c3d4e5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, column) —— 均为 NOT NULL Numeric(12,2)。
_COLUMNS: list[tuple[str, str]] = [
    ("daily_settlements", "total_sales"),
    ("daily_settlements", "total_payments"),
    ("daily_settlements", "cash_amount"),
    ("daily_settlements", "credit_amount"),
    ("daily_settlements", "diff_amount"),
]


def upgrade() -> None:
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(
                column,
                existing_type=sa.Numeric(12, 2),
                nullable=False,
                server_default="0",
            )


def downgrade() -> None:
    # 回退为无 DDL 默认（NOT NULL 保留）：旁路 INSERT 必须显式给值。
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(
                column,
                existing_type=sa.Numeric(12, 2),
                nullable=False,
                server_default=sa.text("NULL"),
            )
