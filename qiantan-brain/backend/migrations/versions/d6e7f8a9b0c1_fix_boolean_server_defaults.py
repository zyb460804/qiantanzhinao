"""布尔列默认值改布尔字面量（suppliers.is_blacklisted / customer_credit_profiles.is_blocked）

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-10-31

BUG-19：d5e6f7a8b0c1 用 server_default="false"（字符串）建列，SQLite DDL
落成 DEFAULT 'false'——旁路 INSERT（修复脚本/种子/人工 SQL）省略该列时
读回 text 'false'，Python bool('false')=True，「未拉黑/未停赊」被读成
「已拉黑/停赊」，赊账与供应商管理口径反转。

本迁移把两列默认值改为布尔字面量 false（sa.false()：PG 渲染 false、
SQLite 渲染 0），与模型侧（catalog.py Supplier.is_blacklisted、
accounts.py CustomerCreditProfile.is_blocked，server_default=sa.false()）
一字不差。存量行已是 integer 0（ORM 写入），无需数据修复。
batch_alter_table：SQLite 整表重建，PG 原生 ALTER COLUMN SET DEFAULT。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "d6e7f8a9b0c1"
down_revision: str | None = "c5d6e7f8a9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, column) —— 两列均为 NOT NULL Boolean。
_COLUMNS: list[tuple[str, str]] = [
    ("suppliers", "is_blacklisted"),
    ("customer_credit_profiles", "is_blocked"),
]


def upgrade() -> None:
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(
                column,
                existing_type=sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )


def downgrade() -> None:
    # 回退到历史字符串默认值（仅保持结构可逆；语义缺陷见模块头）。
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column(
                column,
                existing_type=sa.Boolean(),
                nullable=False,
                server_default=sa.text("'false'"),
            )
