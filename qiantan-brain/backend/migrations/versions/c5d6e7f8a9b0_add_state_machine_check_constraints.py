"""补齐 8 个状态机/方向 CHECK 约束（对齐 ORM 模型）

Revision ID: c5d6e7f8a9b0
Revises: b3c4d5e6f7a8
Create Date: 2026-10-31

BUG-18：模型侧（app/models/pos.py:32,104,108、purchase.py:28,33、
batch.py:27、accounts.py:43,88）声明的 8 个 CHECK 约束在任何迁移里都不
存在——迁移库可落未知支付方式/错误方向等脏状态，create_all 库则报错，
两条建表路径行为分叉。本迁移按模型原文逐字补齐：

  ck_sale_order_status            sale_orders.status
  ck_payment_method               payments.method
  ck_payment_status               payments.status
  ck_purchase_list_status         purchase_lists.status
  ck_purchase_list_payment_status purchase_lists.payment_status
  ck_batch_lifecycle_status       batch_lifecycles.status
  ck_supplier_payable_direction   supplier_payables.direction
  ck_customer_receivable_direction customer_receivables.direction

存量库已核实无脏行（每条 NOT IN 计数=0）；若在其他库上存在脏数据，
ALTER 会直接失败——脏行本身违反状态机口径，应当先修数再迁移，
不做静默清洗。batch_alter_table 在 SQLite 上整表重建（承载 CHECK），
PG 上原生 ADD CONSTRAINT；按名反射检查，已存在则跳过（幂等）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "c5d6e7f8a9b0"
down_revision: str | None = "b3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, constraint_name, check_expr) —— expr 与 ORM 模型一字不差。
_CHECKS: list[tuple[str, str, str]] = [
    (
        "sale_orders",
        "ck_sale_order_status",
        "status IN ('pending','paid','credit','partial',"
        "'held','cancelled','partial_refund','refunded')",
    ),
    ("payments", "ck_payment_method", "method IN ('cash','wechat','alipay','card','credit')"),
    ("payments", "ck_payment_status", "status IN ('success','failed','refunded')"),
    (
        "purchase_lists",
        "ck_purchase_list_status",
        "status IN ('draft','confirmed','partial_arrival','accepted',"
        "'stored','completed','cancelled','returned')",
    ),
    (
        "purchase_lists",
        "ck_purchase_list_payment_status",
        "payment_status IN ('unpaid','partial','credit','paid')",
    ),
    (
        "batch_lifecycles",
        "ck_batch_lifecycle_status",
        "status IN ('pending_acceptance','sellable','near_expiry','locked',"
        "'recalled','destroyed','removed','sold_out','wasted','returned')",
    ),
    ("supplier_payables", "ck_supplier_payable_direction", "direction IN ('purchase','payment')"),
    ("customer_receivables", "ck_customer_receivable_direction", "direction IN ('charge','repay')"),
]


def _has_check(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(ck.get("name") == name for ck in insp.get_check_constraints(table))


def upgrade() -> None:
    for table, name, expr in _CHECKS:
        if _has_check(table, name):
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.create_check_constraint(name, expr)


def downgrade() -> None:
    for table, name, _expr in _CHECKS:
        if not _has_check(table, name):
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(name, type_="check")
