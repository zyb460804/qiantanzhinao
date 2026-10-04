"""订阅消息推送模型 — 经营日报主动触达（PRD docs/prd-daily-report-push.md）.

两张表：
  - push_consents      一次性订阅授权与发送配额（template_key + 商户唯一）
  - notification_logs  下发/跳过流水，P1-2 频控（24h 去重 + 单日上限）的查询源

注意：models/__init__.py 由并行任务占用不能改，本模块不经其聚合导出；
路由/服务/worker 直接 ``from app.models.push import ...``，并经由
app/routers/push.py 的导入链注册进 Base.metadata（create_all 路径）。
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PushConsent(Base):
    __tablename__ = "push_consents"
    __table_args__ = (
        sa.UniqueConstraint(
            "merchant_id", "template_key", name="uq_push_consent_merchant_template"
        ),
        {
            "comment": "订阅消息授权账本：一次性订阅=一次发送配额，允许一次 +1、"
            "下发成功 -1（微信平台一次性订阅消息机制，PRD NG1/R2）"
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False, index=True
    )
    # 订阅消息模板标识。MVP 只有"业务通知"一个模板，预留多模板扩展。
    template_key: Mapped[str] = mapped_column(sa.String(50), nullable=False, default="biz_notice")
    # granted=已授权（配额 > 0 时可下发）；declined=用户拒绝（不再推送，PRD R2）
    status: Mapped[str] = mapped_column(sa.String(20), nullable=False, default="granted")
    # 一次性订阅配额：wx.requestSubscribeMessage 每允许一次 +1，每条订阅消息 -1
    quota_remaining: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    # 最近一次授权（"允许"）时间，naive UTC（全仓时间列约定）
    last_subscribed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), onupdate=sa.func.now()
    )


class NotificationLog(Base):
    __tablename__ = "notification_logs"
    __table_args__ = {
        "comment": "订阅消息下发流水：sent/skipped_no_quota/skipped_disabled/failed；"
        "24h 同事件去重与单商户日上限（P1-2）均查本表 status='sent' 行"
    }

    id: Mapped[uuid.UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("merchants.id"), nullable=False, index=True
    )
    # 事件键：low_stock:{product_name} / rain_tomorrow / expiring_batch（PRD R3）
    event_key: Mapped[str] = mapped_column(sa.String(120), nullable=False, index=True)
    # sent=已下发；skipped_no_quota=无配额/未授权；skipped_disabled=商户关闭推送；failed=微信侧失败
    status: Mapped[str] = mapped_column(sa.String(30), nullable=False)
    # 补充说明（文案摘要 / 跳过原因 / 失败 errmsg）
    detail: Mapped[str | None] = mapped_column(sa.Text)
    # naive UTC；建索引供 24h 去重与单日上限窗口查询
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime, server_default=sa.func.now(), nullable=False, index=True
    )
