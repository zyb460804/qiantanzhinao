"""统一文本列中 UUID 的 32 位无连字符口径（BUG-42/BUG-43）

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-10-31

BUG-42：sa.Uuid 列在 SQLite/PG 落 CHAR(32) 无连字符 hex；raw SQL/种子脚本
用带连字符格式写入的行成为「幽灵数据」——整表 select 可见、按 UUID 主键
参数化寻址恒 miss。dev 库实测 subscriptions 混入 1 行 35 字符连字符 id。

BUG-43：admin_audit_logs.admin_id 是 sa.String(36)，写入端 log_action 曾
str(uuid) 落 36 位带连字符（46/46 行），而 platform_admins.id 是 CHAR(32)
无连字符——两表字符串级 join/等值过滤不命中。

本迁移对两列做全表归一化：id = REPLACE(col, '-', '')。对已是 32 位 hex
的行是无操作；带连字符的行归一为与 CHAR(32) 主键同口径（修复脚本/种子
连字符写入的行从此可按 uuid.UUID 寻址）。写入端已同步改为归一化写入
（app/core/audit.py），杜绝新脏数据。saas_invoices.subscription_id 引用
subscriptions.id，dev 库 0 行且无连字符引用（已核实），归一化安全；
其他库若存在连字符 FK 引用需先同口径归一化再跑本迁移。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "f8a9b0c1d2e3"
down_revision: str | None = "e7f8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, column) —— 全表归一化（REPLACE 对 32 位 hex 行为 no-op）。
_COLUMNS: list[tuple[str, str]] = [
    ("subscriptions", "id"),
    ("admin_audit_logs", "admin_id"),
]


def upgrade() -> None:
    for table, column in _COLUMNS:
        t = sa.table(table, sa.column(column, sa.String))
        op.get_bind().execute(
            sa.update(t).values({column: sa.func.replace(getattr(t.c, column), "-", "")})
        )


def downgrade() -> None:
    # 不可逆：归一化丢弃了连字符位置信息，无法还原原始格式（也不应还原——
    # 归一化口径即修复目标）。
    pass
