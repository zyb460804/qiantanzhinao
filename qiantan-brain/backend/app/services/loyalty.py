"""熟客集点卡 service — 收款累点 / 集满抵扣（轻营销闭环）。

设计要点：
- 身份与赊账 ledger / 熟客雷达同源：customer_name 粒度，无会员注册。
- 配置存 Merchant.preferences["loyalty"]（push_enabled 同款 JSON 偏好，
  不新增 settings 表）；缺省即默认规则，商户 PUT 一次即可生效。
- 点为商户内虚拟资产：只写 loyalty_ledger / loyalty_events，不触碰
  payments / customer_receivables / 日结四流恒等式。
- 幂等：loyalty_events (merchant_id, order_id, kind) 唯一 —— 同一订单至多
  earn 一次 / redeem 一次；先查后写 + 唯一约束双保险，网络重试不重复记账。
- 并发：余额行 SELECT ... FOR UPDATE 锁行后再校验、再增减，防两单并发
  超扣（与 pos.pay_sale_order 的订单行锁同风格）；SQLite 单写者天然串行。
- 全部查询走 ORM 表达式（参数绑定由 SQLAlchemy 承担），金额用 Decimal。
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.models.loyalty import LoyaltyEvent, LoyaltyLedger
from app.models.merchant import Merchant


# 默认集点规则（PUT /loyalty/settings 可覆盖；字段含义见 normalize_loyalty_settings）
DEFAULT_LOYALTY_SETTINGS: dict = {
    "enabled": True,  # 集点功能开关
    "spend_per_point": 10,  # 每实付 N 元累计 1 点
    "points_per_yuan": 10,  # 抵扣比例：每 N 点抵 1 元立减
    "threshold": 50,  # 集满阈值：点数达标解锁一次性立减额度
}

# settings 字段取值边界（PUT 校验口径，路由层复用）
LOYALTY_SETTING_BOUNDS = {
    "spend_per_point": (1, 100000),
    "points_per_yuan": (1, 10000),
    "threshold": (1, 1000000),
}


def normalize_loyalty_settings(merchant: Merchant | None) -> dict:
    """读取并归一化商户集点配置 —— 类型收口 + 边界钳制，坏配置不炸链路。

    preferences["loyalty"] 缺失/字段缺失/类型漂移时逐字段回退默认值，
    保证收款累点主链路永不因坏配置中断。
    """
    raw: dict = {}
    if merchant is not None:
        prefs = merchant.preferences or {}
        loyalty_cfg = prefs.get("loyalty")
        if isinstance(loyalty_cfg, dict):
            raw = loyalty_cfg
    merged = dict(DEFAULT_LOYALTY_SETTINGS)
    if raw:
        merged["enabled"] = bool(raw.get("enabled", DEFAULT_LOYALTY_SETTINGS["enabled"]))
        for key, (low, high) in LOYALTY_SETTING_BOUNDS.items():
            try:
                value = int(raw.get(key, DEFAULT_LOYALTY_SETTINGS[key]))
            except (TypeError, ValueError):
                value = DEFAULT_LOYALTY_SETTINGS[key]
            merged[key] = max(low, min(high, value))
    return merged


async def _get_settings(db: AsyncSession, merchant_id: uuid.UUID) -> dict:
    merchant = await db.get(Merchant, merchant_id)
    return normalize_loyalty_settings(merchant)


async def get_or_create_ledger(
    db: AsyncSession, merchant_id: uuid.UUID, customer_name: str
) -> LoyaltyLedger:
    """取（或初始化）熟客点数余额行。调用方需要锁行时自行 with_for_update。"""
    clean_name = customer_name.strip()
    ledger = (
        await db.execute(
            select(LoyaltyLedger).where(
                LoyaltyLedger.merchant_id == merchant_id,
                LoyaltyLedger.customer_name == clean_name,
            )
        )
    ).scalar_one_or_none()
    if ledger is None:
        try:
            async with db.begin_nested():
                ledger = LoyaltyLedger(merchant_id=merchant_id, customer_name=clean_name, points=0)
                db.add(ledger)
                await db.flush()
        except IntegrityError:
            ledger = (
                await db.execute(
                    select(LoyaltyLedger).where(
                        LoyaltyLedger.merchant_id == merchant_id,
                        LoyaltyLedger.customer_name == clean_name,
                    )
                )
            ).scalar_one()
    return ledger


async def earn_points_for_paid_order(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_name: str | None,
    paid_amount: Decimal,
) -> dict | None:
    """收款成功后按实付累点（在订单同一事务内调用，随外层 commit 落库）。

    返回 {"earned": int, "points": int}；功能关闭 / 无可累点 / 幂等命中时
    返回 None 或 earned=0，绝不抛异常阻断收款主链路。
    """
    clean_name = (customer_name or "").strip()
    settings = await _get_settings(db, merchant_id)
    if not settings["enabled"] or paid_amount <= 0 or not clean_name:
        return None
    # 幂等预检：同订单已 earn 过（离线重放/重试）直接跳过
    existing = (
        await db.execute(
            select(LoyaltyEvent.id).where(
                LoyaltyEvent.merchant_id == merchant_id,
                LoyaltyEvent.order_id == order_id,
                LoyaltyEvent.kind == "earn",
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None

    earned = int(Decimal(str(paid_amount)) // settings["spend_per_point"])
    if earned <= 0:
        return None

    # 先 upsert 余额行再行锁（锁后累加，防并发双单少记）
    await get_or_create_ledger(db, merchant_id, clean_name)
    ledger = await _lock_ledger(db, merchant_id, clean_name)
    if ledger is None:  # pragma: no cover — 上一行刚 upsert 过，防御分支
        ledger = await get_or_create_ledger(db, merchant_id, clean_name)
    ledger.points = int(ledger.points) + earned
    db.add(
        LoyaltyEvent(
            merchant_id=merchant_id,
            customer_name=clean_name,
            order_id=order_id,
            delta=earned,
            balance_after=int(ledger.points),
            kind="earn",
            note="收款累点",
        )
    )
    return {"earned": earned, "points": int(ledger.points)}


async def reverse_points_for_refund(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    order_id: uuid.UUID,
    refund_amount: Decimal,
    order_total: Decimal,
    *,
    is_full_refund: bool = False,
) -> dict | None:
    """订单退款时按比例扣回该笔订单已累计的集点（在退款同一事务内调用）。

    - 使用 kind='expiry' + order_id=None + note 标记 `[order:<id>]` 避开
      (merchant_id, order_id, kind) 唯一约束并满足 ck_loyalty_event_kind 校验；
    - 支持多次部分退款累计扣回，总扣回不超过原 earn 点数且不将余额扣成负数。
    """
    if refund_amount <= 0 or order_total <= 0:
        return None

    earn_event = (
        await db.execute(
            select(LoyaltyEvent).where(
                LoyaltyEvent.merchant_id == merchant_id,
                LoyaltyEvent.order_id == order_id,
                LoyaltyEvent.kind == "earn",
            )
        )
    ).scalar_one_or_none()
    if earn_event is None or int(earn_event.delta) <= 0:
        return None

    total_earned = int(earn_event.delta)
    order_tag = f"[order:{order_id}]"
    already_reversed_raw = (
        await db.execute(
            select(func.coalesce(func.sum(-LoyaltyEvent.delta), 0)).where(
                LoyaltyEvent.merchant_id == merchant_id,
                LoyaltyEvent.customer_name == earn_event.customer_name,
                LoyaltyEvent.kind == "expiry",
                LoyaltyEvent.note.contains(order_tag, autoescape=True),
            )
        )
    ).scalar_one()
    already_reversed = max(int(already_reversed_raw or 0), 0)
    remaining_reversible = max(total_earned - already_reversed, 0)
    if remaining_reversible <= 0:
        return None

    if is_full_refund or refund_amount >= order_total:
        to_reverse = remaining_reversible
    else:
        proportional = int((Decimal(total_earned) * refund_amount) // order_total)
        to_reverse = min(proportional, remaining_reversible)
    if to_reverse <= 0:
        return None

    clean_name = earn_event.customer_name.strip()
    ledger = await _lock_ledger(db, merchant_id, clean_name)
    if ledger is None:
        return None

    current_points = max(int(ledger.points), 0)
    actual_deduct = min(to_reverse, current_points)
    if actual_deduct <= 0:
        return None

    ledger.points = int(ledger.points) - actual_deduct
    db.add(
        LoyaltyEvent(
            merchant_id=merchant_id,
            customer_name=clean_name,
            order_id=None,
            delta=-actual_deduct,
            balance_after=int(ledger.points),
            kind="expiry",
            note=f"退款扣回积分 {order_tag}",
        )
    )
    return {"reversed": actual_deduct, "points": int(ledger.points)}


async def _lock_ledger(
    db: AsyncSession, merchant_id: uuid.UUID, customer_name: str
) -> LoyaltyLedger | None:
    """行锁读取余额（必须在已 flush 过 upsert 行的事务内调用才有效）。"""
    return (
        await db.execute(
            select(LoyaltyLedger)
            .where(
                LoyaltyLedger.merchant_id == merchant_id,
                LoyaltyLedger.customer_name == customer_name,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()


async def redeem_points_for_order(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    customer_name: str,
    order_id: uuid.UUID,
    payable: Decimal,
) -> dict:
    """集满解锁的一次性立减：扣点 + 计算抵扣金额（事务内，随订单 commit）。

    规则：
    - 仅当当前点数 ≥ threshold（集满）才允许抵扣；
    - 立减额 = floor(points / points_per_yuan) 元，与「优惠不能吃光全单」
      口径一致，至少保留 0.01 元应收（单笔支付金额必须 > 0 的既有校验）；
    - 只扣实际用掉的点数（立减元数 × points_per_yuan），余额保留。

    余额行先 upsert 再 FOR UPDATE 行锁，锁后校验集满与余额，防并发双单超扣。
    """
    settings = await _get_settings(db, merchant_id)
    if not settings["enabled"]:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.BAD_REQUEST,
            detail="集点功能未开启，请在摊位设置中开启后再使用",
        )
    await get_or_create_ledger(db, merchant_id, customer_name)
    ledger = await _lock_ledger(db, merchant_id, customer_name)
    if ledger is None:  # pragma: no cover — 上一行刚 upsert 过，防御分支
        raise BizHTTPException(
            status_code=409, biz_code=ErrorCode.STATE_CONFLICT, detail="集点余额不存在"
        )
    current = int(ledger.points)
    if current < settings["threshold"]:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail=f"集点未满 {settings['threshold']} 点（当前 {current} 点），暂不可抵扣",
        )
    headroom = int(Decimal(str(payable)) - Decimal("0.01"))
    discount_yuan = min(current // settings["points_per_yuan"], max(headroom, 0))
    if discount_yuan < 1:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.AMOUNT_INVALID,
            detail="本单金额不足 1 元，用点抵扣无从立减",
        )
    points_used = discount_yuan * settings["points_per_yuan"]
    if points_used > current:  # pragma: no cover — floor 除法保证，防御分支
        raise BizHTTPException(
            status_code=409, biz_code=ErrorCode.STATE_CONFLICT, detail="集点余额不足"
        )
    ledger.points = current - points_used
    db.add(
        LoyaltyEvent(
            merchant_id=merchant_id,
            customer_name=customer_name,
            order_id=order_id,
            delta=-points_used,
            balance_after=int(ledger.points),
            kind="redeem",
            note=f"用点抵扣立减 {discount_yuan} 元",
        )
    )
    return {
        "discount": Decimal(discount_yuan).quantize(Decimal("0.01")),
        "points_used": points_used,
        "points_after": int(ledger.points),
    }


async def get_customer_loyalty(
    db: AsyncSession, merchant_id: uuid.UUID, customer_name: str
) -> dict:
    """单熟客点数概览（POS 徽标 / 详情用）。"""
    settings = await _get_settings(db, merchant_id)
    ledger = (
        await db.execute(
            select(LoyaltyLedger).where(
                LoyaltyLedger.merchant_id == merchant_id,
                LoyaltyLedger.customer_name == customer_name,
            )
        )
    ).scalar_one_or_none()
    points = int(ledger.points) if ledger else 0
    ready = bool(settings["enabled"] and points >= settings["threshold"])
    discount_yuan = 0
    if ready and settings["points_per_yuan"] > 0:
        discount_yuan = points // settings["points_per_yuan"]
    return {
        "customer_name": customer_name,
        "points": points,
        "threshold": settings["threshold"],
        "ready": ready,
        "enabled": settings["enabled"],
        "discount_available": discount_yuan if ready else 0,
        "updated_at": ledger.updated_at.isoformat() if ledger and ledger.updated_at else None,
    }


async def list_loyalty_ranking(
    db: AsyncSession, merchant_id: uuid.UUID, limit: int = 50
) -> list[dict]:
    """集点排行（点数降序），附集满标记 —— 熟客雷达页排行/待发放列表数据源。"""
    settings = await _get_settings(db, merchant_id)
    rows = (
        (
            await db.execute(
                select(LoyaltyLedger)
                .where(
                    LoyaltyLedger.merchant_id == merchant_id,
                    LoyaltyLedger.points > 0,
                )
                .order_by(LoyaltyLedger.points.desc(), LoyaltyLedger.updated_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "customer_name": row.customer_name,
            "points": int(row.points),
            "ready": bool(settings["enabled"] and int(row.points) >= settings["threshold"]),
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in rows
    ]
