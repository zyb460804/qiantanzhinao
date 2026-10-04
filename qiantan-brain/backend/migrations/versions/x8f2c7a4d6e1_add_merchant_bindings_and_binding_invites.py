"""add merchant_bindings and binding_invites tables (multi-stall MVP)

Revision ID: x8f2c7a4d6e1
Revises: x4a5b6c7d8e9
Create Date: 2026-10-01

多摊位 MVP 建表：
  - merchant_bindings：微信 openid 对额外商户的 member 归属，
    UNIQUE(wechat_openid, merchant_id) 兑换幂等的约束基础；
  - binding_invites：商户 owner 签发的一次性邀请码（code 唯一、
    10 分钟过期、used_at 标记作废）。

手写迁移（不 autogenerate）：merchant_binding 模型未导出到
app/models/__init__.py（该文件冻结），upgrade/downgrade 显式列 DDL。
表注释沿用 w3x7y9z1a5c7 的快照约定：PG/MySQL 写 COMMENT ON，
SQLite（无该语法）跳过，注释仅存于 ORM 元数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect


revision: str = "x8f2c7a4d6e1"
down_revision: str | None = "x4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE_COMMENTS: dict[str, str] = {
    "merchant_bindings": (
        "多摊位绑定：微信 openid 对额外商户的 member 归属（owner 归属仍在 merchants.wechat_openid）"
    ),
    "binding_invites": "多摊位绑定邀请码：商户 owner 签发、其他微信号兑换的一次性凭证",
}


def _supports_comments() -> bool:
    bind = op.get_bind()
    return bind.dialect.name in ("postgresql", "mysql")


def upgrade() -> None:
    op.create_table(
        "merchant_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("wechat_openid", sa.String(64), nullable=False),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("display_name", sa.String(50), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "wechat_openid", "merchant_id", name="uq_merchant_bindings_openid_merchant"
        ),
    )
    op.create_index("ix_merchant_bindings_wechat_openid", "merchant_bindings", ["wechat_openid"])
    op.create_index("ix_merchant_bindings_merchant_id", "merchant_bindings", ["merchant_id"])

    op.create_table(
        "binding_invites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "merchant_id",
            sa.Uuid(),
            sa.ForeignKey("merchants.id"),
            nullable=False,
        ),
        sa.Column("code", sa.String(12), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.UniqueConstraint("code", name="uq_binding_invites_code"),
    )
    op.create_index("ix_binding_invites_merchant_id", "binding_invites", ["merchant_id"])

    if _supports_comments():
        for table, comment in _TABLE_COMMENTS.items():
            op.create_table_comment(table, comment)


def downgrade() -> None:
    if _supports_comments() and _tables_exist(("binding_invites", "merchant_bindings")):
        for table in _TABLE_COMMENTS:
            op.drop_table_comment(table)
    op.drop_index("ix_binding_invites_merchant_id", table_name="binding_invites")
    op.drop_table("binding_invites")
    op.drop_index("ix_merchant_bindings_merchant_id", table_name="merchant_bindings")
    op.drop_index("ix_merchant_bindings_wechat_openid", table_name="merchant_bindings")
    op.drop_table("merchant_bindings")


def _tables_exist(tables: tuple[str, ...]) -> bool:
    """downgrade 幂等防御：表已被人工清理时不再对注释做无谓 drop。"""
    bind = op.get_bind()
    existing = set(inspect(bind).get_table_names())
    return all(t in existing for t in tables)
