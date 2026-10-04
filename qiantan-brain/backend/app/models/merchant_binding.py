"""多摊位绑定模型（MVP）：同一微信号可归属/切换多个商户。

业务背景：多摊位扩张商户（一个微信开了 N 个摊位）无法用同一账号登录。
数据模型不变（每摊位=一商户），通过 MerchantBinding 把微信号以
"member" 角色挂到额外商户上：

  - owner 归属：Merchant.wechat_openid == openid（现状，登录即选它）
  - member 归属：MerchantBinding(wechat_openid, merchant_id)

BindingInvite 是商户 owner 签发的一次性邀请码（10 分钟有效），
另一微信号在登录态下兑换即建立 binding。

注意：本模块不加入 app/models/__init__.py 的导出（该文件冻结），
消费方（app/routers/auth.py、tests/test_merchant_bindings.py）直接
import 本模块；表结构由迁移 x8f2c7a4d6e1 创建。
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MerchantBinding(Base):
    """微信号 → 商户的 member 归属（多摊位）。

    UNIQUE(wechat_openid, merchant_id) 保证同一微信号对同一商户只有
    一条 binding，兑换流程据此实现幂等。
    """

    __tablename__ = "merchant_bindings"
    __table_args__ = (
        sa.UniqueConstraint(
            "wechat_openid", "merchant_id", name="uq_merchant_bindings_openid_merchant"
        ),
        {
            "comment": (
                "多摊位绑定：微信 openid 对额外商户的 member 归属"
                "（owner 归属仍在 merchants.wechat_openid）"
            )
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    # 归属主体：微信号。与 merchants.wechat_openid 同源（登录时由
    # code2session 换得，存于 token 主体商户行），不接受请求体注入。
    wechat_openid: Mapped[str] = mapped_column(sa.String(64), nullable=False, index=True)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False, index=True
    )
    # 摊位在「我的摊位列表」里的展示名；空则回退商户名。
    display_name: Mapped[str | None] = mapped_column(sa.String(50))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )


class BindingInvite(Base):
    """多摊位绑定邀请码：商户 owner 签发，另一微信号兑换。

    code 由 secrets.token_hex(5).upper() 生成（10 个十六进制大写字符）；
    expires_at 默认签发后 10 分钟，used_at 非空即作废（一次性）。
    """

    __tablename__ = "binding_invites"
    __table_args__ = {"comment": "多摊位绑定邀请码：商户 owner 签发、其他微信号兑换的一次性凭证"}

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(sa.String(12), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
