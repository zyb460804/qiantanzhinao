"""add specification_id to sale_order_items / inventory_records

Revision ID: p4q5r6s7t8u9
Revises: n2r3s4t5u6v7
Create Date: 2026-11-13

规格收银（V6）：ProductSpecification 建模早已就位（大果/精品，含相对标准
售价的 price_delta），但销售链路对 specification/spec_id/price_delta 零引用，
规格「建而未卖」。本迁移给销售订单行与库存流水补可空 specification_id：
POS 点单与语音记账可指定规格价，报表按规格聚合销量/销售额占比。

存量行落 NULL = 「按 SKU 标准价销售」口径，读取侧无需任何特判。
库存一期仍按 SKU 总量口径不分规格，该列只服务报表聚合维度。

注：列不带内联 FK —— SQLite 方言不支持 ALTER TABLE ADD CONSTRAINT
（本项目 add_column 迁移的统一惯例，同 inventory_records.client_id /
voice_logs.client_id；FK 关系在 create_all 建表路径由模型定义承载），
引用完整性由应用层复核（pos._resolve_spec_map / voice._resolve_parsed_spec
的商户+归属+活性三重校验）保证，严于 DB 外键。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "p4q5r6s7t8u9"
down_revision: str | None = "n2r3s4t5u6v7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sale_order_items",
        sa.Column("specification_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "inventory_records",
        sa.Column("specification_id", sa.Uuid(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("inventory_records", "specification_id")
    op.drop_column("sale_order_items", "specification_id")
