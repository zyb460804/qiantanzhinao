"""unit_conversions：uq_unit_conv 改为通用行部分唯一索引 + SKU 行普通唯一索引

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-10-31

BUG-20：uq_unit_conv 唯一约束四列含可空 sku_id，NULL 在 SQLite/PG 均不参与
唯一性比较——「sku_id NULL=通用换算」的同 (merchant, from_unit, to_unit)
行可无限重复，DB 端不兜底；筐↔斤换算（成本/库存口径）取哪条取决于查询
顺序，结果不稳定。

本迁移把唯一约束拆成两条部分索引（与 ORM 模型一致，见
app/models/catalog.py UnitConversion.__table_args__）：
  - uq_unit_conv_generic   UNIQUE (merchant_id, from_unit, to_unit)
                           WHERE sku_id IS NULL   —— 通用换算唯一
  - uq_unit_conv_per_sku   UNIQUE (merchant_id, from_unit, to_unit, sku_id)
                           WHERE sku_id IS NOT NULL —— SKU 级换算唯一

存量库（dev）已实测无重复行；若其他存量库存在重复，唯一索引创建会直接
失败——重复换算行本身是脏数据（同键不同 factor 导致取值不确定），应先
人工清理（保留 created_at 最新一条）再迁移，不做静默改数。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "e7f8a9b0c1d2"
down_revision: str | None = "d6e7f8a9b0c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GENERIC_INDEX = "uq_unit_conv_generic"
_PER_SKU_INDEX = "uq_unit_conv_per_sku"
_OLD_CONSTRAINT = "uq_unit_conv"


def _has_index(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(ix.get("name") == name for ix in insp.get_indexes(table))


def _has_unique_constraint(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(uc.get("name") == name for uc in insp.get_unique_constraints(table))


def upgrade() -> None:
    if _has_unique_constraint("unit_conversions", _OLD_CONSTRAINT):
        with op.batch_alter_table("unit_conversions") as batch_op:
            batch_op.drop_constraint(_OLD_CONSTRAINT, type_="unique")
    if not _has_index("unit_conversions", _GENERIC_INDEX):
        op.create_index(
            _GENERIC_INDEX,
            "unit_conversions",
            ["merchant_id", "from_unit", "to_unit"],
            unique=True,
            sqlite_where=sa.text("sku_id IS NULL"),
            postgresql_where=sa.text("sku_id IS NULL"),
        )
    if not _has_index("unit_conversions", _PER_SKU_INDEX):
        op.create_index(
            _PER_SKU_INDEX,
            "unit_conversions",
            ["merchant_id", "from_unit", "to_unit", "sku_id"],
            unique=True,
            sqlite_where=sa.text("sku_id IS NOT NULL"),
            postgresql_where=sa.text("sku_id IS NOT NULL"),
        )


def downgrade() -> None:
    if _has_index("unit_conversions", _PER_SKU_INDEX):
        op.drop_index(_PER_SKU_INDEX, table_name="unit_conversions")
    if _has_index("unit_conversions", _GENERIC_INDEX):
        op.drop_index(_GENERIC_INDEX, table_name="unit_conversions")
    if not _has_unique_constraint("unit_conversions", _OLD_CONSTRAINT):
        with op.batch_alter_table("unit_conversions") as batch_op:
            batch_op.create_unique_constraint(
                _OLD_CONSTRAINT, ["merchant_id", "from_unit", "to_unit", "sku_id"]
            )
