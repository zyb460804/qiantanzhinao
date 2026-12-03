"""N2 第三轮：核心高频表复合索引 + sale_orders.source_stall_code

Revision ID: n2r3s4t5u6v7
Revises: m3n4p5q6r7s8
Create Date: 2026-11-07

- A2-01（P1）：补 9 个复合/关联索引，服务报表 / 日结 / COGS 的
  ``merchant_id + 时间窗`` 范围扫描与「按订单批量取行项目」：
  inventory_records(merchant_id,event_time)、
  sale_orders/payments/voice_logs/customer_receivables/supplier_payables
  的 (merchant_id,created_at)、sale_order_items(order_id)、
  sale_order_items(merchant_id,sku_id)、
  current_inventory(merchant_id,sku_id)。
  对应 ORM 的 __table_args__ 同步声明同名 sa.Index，防模型/迁移漂移。
- A3-02（P2）：sale_orders.source_stall_code 可空列，顾客自助单落签发码，
  查单时作第二因子；NULL 的历史订单保持旧查单行为（兼容存量）。

双库兼容：普通 ``op.create_index``（SQLite / PostgreSQL 均支持），显式
索引名 + 反射存在性判断（可重复执行）；downgrade 完整 DropIndex/DropColumn。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "n2r3s4t5u6v7"
down_revision: str | None = "m3n4p5q6r7s8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# (索引名, 表名, 列) —— 名称与 app/models/* 下 sa.Index 声明逐字一致。
_INDEXES: list[tuple[str, str, list[str]]] = [
    ("ix_inventory_records_merchant_event_time", "inventory_records", ["merchant_id", "event_time"]),
    ("ix_sale_orders_merchant_created_at", "sale_orders", ["merchant_id", "created_at"]),
    ("ix_payments_merchant_created_at", "payments", ["merchant_id", "created_at"]),
    ("ix_voice_logs_merchant_created_at", "voice_logs", ["merchant_id", "created_at"]),
    (
        "ix_customer_receivables_merchant_created_at",
        "customer_receivables",
        ["merchant_id", "created_at"],
    ),
    (
        "ix_supplier_payables_merchant_created_at",
        "supplier_payables",
        ["merchant_id", "created_at"],
    ),
    ("ix_sale_order_items_order_id", "sale_order_items", ["order_id"]),
    ("ix_sale_order_items_merchant_sku", "sale_order_items", ["merchant_id", "sku_id"]),
    ("ix_current_inventory_merchant_sku", "current_inventory", ["merchant_id", "sku_id"]),
]


def _index_names(table: str) -> set[str]:
    """反射该表已存在的显式索引名（每次重新 inspect，避免 ALTER 后缓存过期）。"""
    return {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    # --- A3-02：顾客自助单签发码（可空；历史行 NULL 保持旧查单行为）---
    sale_cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sale_orders")}
    if "source_stall_code" not in sale_cols:
        op.add_column(
            "sale_orders",
            sa.Column("source_stall_code", sa.String(32), nullable=True),
        )

    # --- A2-01：显式索引名 + 存在性判断（幂等，双库兼容）---
    for name, table, cols in _INDEXES:
        if name not in _index_names(table):
            op.create_index(name, table, cols)


def downgrade() -> None:
    for name, table, _cols in reversed(_INDEXES):
        if name in _index_names(table):
            op.drop_index(name, table_name=table)

    sale_cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sale_orders")}
    if "source_stall_code" in sale_cols:
        op.drop_column("sale_orders", "source_stall_code")
