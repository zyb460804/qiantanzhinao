"""fix specification_id FKs and loyalty ledger indexes drift

Revision ID: q5r6s7t8u9v0
Revises: p4q5r6s7t8u9
Create Date: 2026-11-20

修复 Alembic 漂移（BE-007/BE-008）：
- inventory_records / sale_order_items 的 specification_id 在 ORM 中声明了
  ForeignKey("product_specifications.id")，但 p4q5r6s7t8u9 只加了裸列；
  本迁移用 batch_alter_table（SQLite 重建表 / PG 直接 ADD CONSTRAINT）补齐外键。
- loyalty_ledger 的两个索引在 ORM 中声明，部分存量库缺失；幂等补建。
所有步骤先反射检查，已存在则跳过，可对任意历史状态的库安全重复执行。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q5r6s7t8u9v0"
down_revision: str | None = "p4q5r6s7t8u9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SPEC_FK_TABLES = ("inventory_records", "sale_order_items")
# (index_name, table, columns)：ORM 已声明；存量库（如 qiantan_dev.db）缺失则幂等补建
_INDEXES = (
    ("ix_loyalty_ledger_merchant_id", "loyalty_ledger", ["merchant_id"]),
    ("ix_loyalty_ledger_merchant_points", "loyalty_ledger", ["merchant_id", "points"]),
    ("ix_loyalty_events_merchant_id", "loyalty_events", ["merchant_id"]),
    ("ix_loyalty_events_merchant_customer", "loyalty_events", ["merchant_id", "customer_name"]),
    ("ix_sku_barcode_per_merchant", "product_skus", ["merchant_id", "barcode"]),
)


def _has_spec_fk(insp: sa.Inspector, table: str) -> bool:
    for fk in insp.get_foreign_keys(table):
        if fk.get("referred_table") == "product_specifications" and fk.get(
            "constrained_columns"
        ) == ["specification_id"]:
            return True
    return False


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    for table in _SPEC_FK_TABLES:
        if not _has_spec_fk(insp, table):
            fk_name = f"fk_{table}_specification_id"
            with op.batch_alter_table(table) as batch_op:
                batch_op.create_foreign_key(
                    fk_name,
                    "product_specifications",
                    ["specification_id"],
                    ["id"],
                )

    insp = sa.inspect(bind)
    for name, table, cols in _INDEXES:
        existing = {ix["name"] for ix in insp.get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, cols)


def downgrade() -> None:
    # 仅回退本迁移独有的内容：外键。索引由更早迁移（m3n4p5q6r7s8 / c8d9e0f1a2b3）
    # 拥有，回退时不应删除；ledger 的两个索引由本迁移新增故一并删除。
    insp = sa.inspect(op.get_bind())
    for name, table, _cols in reversed(_INDEXES):
        if table == "loyalty_ledger":
            existing = {ix["name"] for ix in insp.get_indexes(table)}
            if name in existing:
                op.drop_index(name, table_name=table)

    for table in reversed(_SPEC_FK_TABLES):
        if _has_spec_fk(insp, table):
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_constraint(f"fk_{table}_specification_id", type_="foreignkey")
