"""add product_skus.barcode

Revision ID: c8d9e0f1a2b3
Revises: 2b3c4d5e6f7a
Create Date: 2026-10-31

MOD-30：「扫码识货」此前无条码落库字段——scanBarcode 用 s.barcode === code
匹配但 ProductSKU 无该列、接口也不接受，条码→商品映射不可能建立。
补可空 barcode 列 + 同商户普通索引（非唯一：散装称重码/店内外码允许复用）。

注：原 revision id a7b8c9d0e1f2 与既有订阅迁移重名（Multiple head revisions），
重命名为 c8d9e0f1a2b3。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8d9e0f1a2b3"
down_revision: str | None = "2b3c4d5e6f7a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "product_skus",
        sa.Column("barcode", sa.String(32), nullable=True),
    )
    op.create_index(
        "ix_sku_barcode_per_merchant",
        "product_skus",
        ["merchant_id", "barcode"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_sku_barcode_per_merchant", table_name="product_skus")
    op.drop_column("product_skus", "barcode")
