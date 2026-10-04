"""共享日结守卫 —— P2-3 日结锁 TOCTOU 竞态修复的业务侧统一入口。

修复前的竞态（check-then-act 无锁）：
  - 业务写入侧守卫（pos/voice/inventory 三处各自实现）只做普通
    ``select(DailySettlement).where(status=="closed")`` 检查，不加任何锁；
  - 日结侧 ``close_daily_settlement`` 算完快照后才落 settlement 行，同样无锁。
  后果：并发下业务流水可以在「日结快照已算完 → close 提交之前」入账，
  日结快照漏记该笔（审计实测口径脱节：日结 9.5 元 vs 日报 220.5 元）。

为什么锁 Merchant 行而不是 settlement 行：
  当天的 DailySettlement 行在首次日结前**不存在**，而 PostgreSQL 对不存在的
  行执行 SELECT ... FOR UPDATE 不会加任何锁（无行可锁），堵不住「无行 →
  close 并发 INSERT」的窗口。Merchant 行恒存在（鉴权依赖 ``get_current_merchant``
  已保证），以它做**每商户串行化点**：业务写入与日结 close 都先抢同一把
  商户行锁，谁先拿到谁先走——close 拿到后，后续业务守卫会看到 closed 状态
  被 409 拦截；业务先拿到，close 的快照计算必然等到该业务提交后才开始，
  快照必含该笔。不同商户锁不同行，互不阻塞。

锁序约束（必须遵守，防 ABBA 死锁）：
  全库既有锁序 = VoiceLog 行锁 → InventoryRecord 行锁 → 批次行锁（id 升序）
  （见 app/services/voice_ledger.py 模块头注释）。Merchant 锁必须永远在
  这些锁**之前**获取，即完整锁序为：
      Merchant → VoiceLog → InventoryRecord → 批次（id 升序）
  因此 ``ensure_settlement_open`` 必须在事务最前段（尚未对 VoiceLog /
  InventoryRecord / 批次 / SaleOrder 等任何行加锁时）调用。voice.py 的
  confirm/void/edit 此前是先锁 VoiceLog 再查日结——属于违序，本次修复已
  把守卫挪到 ``with_for_update()`` 查 VoiceLog 之前。

SQLite 测试库说明：
  SQLite 方言静默忽略 FOR UPDATE（不报错、不加锁），单测只能验证守卫的
  行为语义（放行 / 409 文案 / 跨商户隔离）；并发正确性由上述锁序设计保证，
  生产 PG 上行锁真实生效。
"""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import cst_today
from app.models.merchant import Merchant
from app.models.pos import DailySettlement


async def lock_merchant_row(db: AsyncSession, merchant_id: uuid.UUID) -> Merchant:
    """对该商户行加 FOR UPDATE 锁（每商户串行化点），返回商户行。

    日结 close 与业务写入守卫共用本入口：两边抢同一把商户行锁即完成
    串行化。必须在事务最前段调用（先于 VoiceLog / InventoryRecord /
    批次 / SaleOrder 等任何行锁，见模块头锁序约束）。
    """
    merchant = await db.scalar(select(Merchant).where(Merchant.id == merchant_id).with_for_update())
    if merchant is None:
        # 鉴权依赖已保证商户存在；此处仅为防御（不存在则无行可锁，
        # 串行化失效，必须显式失败而不是静默放行）。
        raise HTTPException(status_code=404, detail="商户不存在")
    return merchant


async def ensure_settlement_open(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    action_date: date | None = None,
) -> None:
    """业务写入前置守卫：目标业务日已日结（closed）则 409，否则放行。

    先锁 Merchant 行（串行化点，见 :func:`lock_merchant_row`），再查当日
    closed settlement——锁内的检查才是权威判定，堵住 check-then-act 竞态。

    Args:
        db: 当前请求的异步会话（守卫随调用方事务提交/回滚）。
        merchant_id: 商户 id（鉴权上下文中的 merchant.id）。
        action_date: 业务发生的 CST 业务日；缺省按 ``cst_today()`` 判定
            （离线补账/撤销历史流水等场景按流水的所属业务日传入）。

    Raises:
        HTTPException 404: 商户行不存在（防御路径）。
        HTTPException 409: 该业务日已 closed（文案含日期；reopen 后放行）。
    """
    target_date = action_date or cst_today()
    await lock_merchant_row(db, merchant_id)

    settlement = await db.scalar(
        select(DailySettlement).where(
            DailySettlement.merchant_id == merchant_id,
            DailySettlement.date == target_date,
            DailySettlement.status == "closed",
        )
    )
    if settlement:
        raise HTTPException(
            status_code=409,
            detail=(
                f"日结已关闭({target_date})，不允许新增或修改业务数据；"
                "如需补录请先在 POS 页重新日结"
            ),
        )
