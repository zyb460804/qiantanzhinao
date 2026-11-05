"""顾客扫码点单：sale_orders.source/customer_request_id + customer_stall_codes

Revision ID: b7d3e9f1a4c6
Revises: c3a9d1e7f2b4
Create Date: 2026-11-04

- sale_orders.source：订单来源（pos/voice/customer），NOT NULL server_default='pos'，
  存量行全部回填 pos，向后兼容；
- sale_orders.customer_request_id：顾客下单幂等键（POS/语音单为 NULL），
  附唯一约束 uq_sale_order_customer_request_per_merchant（PG/SQLite 对
  唯一约束中 NULL 互不相等，POS 存量行不受影响）与普通索引；
- ck_sale_order_status：状态域补 'pending_confirm'（待摊主确认的自助单）——
  按 c5d6e7f8a9b0 同款「按名反射检查 → drop + create」，SQLite batch_alter
  整表重建承载 CHECK，PG 原生 DROP/ADD CONSTRAINT；
- customer_stall_codes：摊位顾客点单码表（码值唯一，可停用/轮换）。

存量库脏状态检查：status='pending_confirm' 的行在新约束生效前不可能存在
（旧 CHECK 不含该值，INSERT 即被拒），无需修数。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d3e9f1a4c6"
down_revision: str | None = "c3a9d1e7f2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 与 ORM 模型一字不差（app/models/pos.py ck_sale_order_status）。
_NEW_STATUS_CHECK = (
    "status IN ('pending','pending_confirm','paid','credit','partial',"
    "'held','cancelled','partial_refund','refunded')"
)


def _has_check(table: str, name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return any(ck.get("name") == name for ck in insp.get_check_constraints(table))


def upgrade() -> None:
    # --- sale_orders.source / customer_request_id ---
    insp = sa.inspect(op.get_bind())
    sale_cols = {c["name"] for c in insp.get_columns("sale_orders")}
    if "source" not in sale_cols:
        op.add_column(
            "sale_orders",
            sa.Column("source", sa.String(20), nullable=False, server_default="pos"),
        )
    if "customer_request_id" not in sale_cols:
        op.add_column(
            "sale_orders",
            sa.Column("customer_request_id", sa.String(64), nullable=True),
        )

    # 幂等键唯一约束（列级 NULL 互不相等，POS 存量行全 NULL 不受影响）
    sale_uqs = {uq["name"] for uq in insp.get_unique_constraints("sale_orders")}
    if "uq_sale_order_customer_request_per_merchant" not in sale_uqs:
        with op.batch_alter_table("sale_orders") as batch_op:
            batch_op.create_unique_constraint(
                "uq_sale_order_customer_request_per_merchant",
                ["merchant_id", "customer_request_id"],
            )

    sale_indexes = {ix["name"] for ix in insp.get_indexes("sale_orders")}
    if "ix_sale_orders_customer_request_id" not in sale_indexes:
        op.create_index(
            "ix_sale_orders_customer_request_id", "sale_orders", ["customer_request_id"]
        )

    # --- ck_sale_order_status 补 pending_confirm ---
    if _has_check("sale_orders", "ck_sale_order_status"):
        with op.batch_alter_table("sale_orders") as batch_op:
            batch_op.drop_constraint("ck_sale_order_status", type_="check")
    with op.batch_alter_table("sale_orders") as batch_op:
        batch_op.create_check_constraint("ck_sale_order_status", _NEW_STATUS_CHECK)

    # --- customer_stall_codes 新表 ---
    # SQLite batch_alter_table 整表重建后缓存 inspector 已过期，重新反射。
    insp = sa.inspect(op.get_bind())
    if "customer_stall_codes" not in insp.get_table_names():
        op.create_table(
            "customer_stall_codes",
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column(
                "merchant_id",
                sa.Uuid(),
                sa.ForeignKey("merchants.id"),
                nullable=False,
            ),
            sa.Column("code", sa.String(32), nullable=False, unique=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
                nullable=False,
            ),
            comment="摊位顾客点单码：扫码选单入口码值，可停用/轮换",
        )
        op.create_index(
            "ix_customer_stall_codes_merchant_active",
            "customer_stall_codes",
            ["merchant_id", "is_active"],
        )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "customer_stall_codes" in insp.get_table_names():
        op.drop_index("ix_customer_stall_codes_merchant_active", table_name="customer_stall_codes")
        op.drop_table("customer_stall_codes")

    if _has_check("sale_orders", "ck_sale_order_status"):
        with op.batch_alter_table("sale_orders") as batch_op:
            batch_op.drop_constraint("ck_sale_order_status", type_="check")
    with op.batch_alter_table("sale_orders") as batch_op:
        batch_op.create_check_constraint(
            "ck_sale_order_status",
            "status IN ('pending','paid','credit','partial',"
            "'held','cancelled','partial_refund','refunded')",
        )

    sale_indexes = {ix["name"] for ix in insp.get_indexes("sale_orders")}
    if "ix_sale_orders_customer_request_id" in sale_indexes:
        op.drop_index("ix_sale_orders_customer_request_id", table_name="sale_orders")

    sale_uqs = {uq["name"] for uq in insp.get_unique_constraints("sale_orders")}
    if "uq_sale_order_customer_request_per_merchant" in sale_uqs:
        with op.batch_alter_table("sale_orders") as batch_op:
            batch_op.drop_constraint("uq_sale_order_customer_request_per_merchant", type_="unique")

    sale_cols = {c["name"] for c in insp.get_columns("sale_orders")}
    # 降级前若有自助单（source='customer' / 非 NULL request_id），按无此列的旧库
    # 语义无法保留——明确失败优于静默丢数据（脏行本身违反降级前提）。
    bind = op.get_bind()
    leftovers = bind.execute(
        sa.text(
            "SELECT count(*) FROM sale_orders "
            "WHERE source <> 'pos' OR customer_request_id IS NOT NULL"
        )
    ).scalar()
    if leftovers:
        raise RuntimeError(
            f"sale_orders 存在 {leftovers} 行非 pos 来源/含幂等键的订单，降级会丢失数据，请先清理"
        )
    if "customer_request_id" in sale_cols:
        op.drop_column("sale_orders", "customer_request_id")
    if "source" in sale_cols:
        op.drop_column("sale_orders", "source")
