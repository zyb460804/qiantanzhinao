"""merchant_feedback.created_at 默认值改时间戳（BUG-44）

Revision ID: 0a1b2c3d4e5f
Revises: f8a9b0c1d2e3
Create Date: 2026-10-31

BUG-44：i0d1e2f3a4b5 把 created_at 建为 sa.Date DEFAULT (CURRENT_DATE)，
n5c6d7e8f9a0 把列类型改成 DateTime 时未替换默认值——dev 库 DDL 为
``created_at DATETIME DEFAULT (CURRENT_DATE) NOT NULL``：旁路 INSERT 省略
该列时 'YYYY-MM-DD' 日期文本进 DATETIME 列（时间口径错，跨表时间对比有
偏差）。本迁移把默认值改为 CURRENT_TIMESTAMP（sa.func.now()：PG 渲染
now()，SQLite 渲染 CURRENT_TIMESTAMP），与模型侧 server_default 一字不差
（app/models/feedback.py MerchantFeedback.created_at）。

模型侧 Python default 同步由 datetime.now（本地时区）改为 utc_now()（naive
UTC，全仓口径）；运行时写入端（behavior.py / food_safety.py）已改为
utc_now()。存量 6 行为 ORM 写入的时间戳，无需回填。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0a1b2c3d4e5f"
down_revision: str | None = "f8a9b0c1d2e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("merchant_feedback") as batch_op:
        batch_op.alter_column(
            "created_at",
            existing_type=sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        )


def downgrade() -> None:
    # 回退到历史日期默认值（仅保持结构可逆；时间口径缺陷见模块头）。
    with op.batch_alter_table("merchant_feedback") as batch_op:
        batch_op.alter_column(
            "created_at",
            existing_type=sa.DateTime(),
            nullable=False,
            server_default=sa.text("(CURRENT_DATE)"),
        )
