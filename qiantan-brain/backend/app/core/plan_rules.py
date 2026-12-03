"""套餐生命周期规则 —— ¥0 套餐是永久权益，不参与订阅到期 / 停服。

背景（2026-11-24 隔离副本实证）：租户接入流程给每个租户建的是 ``trialing``
订阅 + 固定周期；worker 到期扫描把 ``trialing`` 一律标 ``past_due``，门禁随即
402「订阅已逾期，请续费后使用」；15 天后 ``expired`` 并自动停服（403）。但
¥0 套餐（free / stall_free）根本没有可付的续期票——``generate_invoices`` 只给
``active`` 订阅出票，零元票也要管理员手工标记已付。于是「摊主免费版」在试用
期满后被整体锁在门外，且无自助恢复路径。产品定位是「免费 + AI 订阅」，免费档
必须永不停服。

规则只有一个判定源：``is_free_plan``（月付、年付价格均为 0）。门禁
（tenant_context.require_active_subscription）、worker 到期扫描与自动停服、
续期出票三处都认这条规则，新增写入路径时同样必须调用，不得各写一份。
"""

from __future__ import annotations

from decimal import Decimal

from app.models.saas import Plan


def is_free_plan(plan: Plan | None) -> bool:
    """¥0 套餐（月付、年付价格均为 0）= 永久权益。

    套餐行缺失（plan is None / 租户未绑套餐）按「不是免费」处理——门禁保持
    fail-closed，配额兜底绑定（auth._bind_free_plan）负责保证租户一定有套餐。
    负价按免费处理：不存在「倒贴钱还要停服」的语义。
    """
    if plan is None:
        return False
    try:
        monthly = Decimal(plan.price_monthly if plan.price_monthly is not None else 0)
        yearly = Decimal(plan.price_yearly if plan.price_yearly is not None else 0)
    except (ArithmeticError, TypeError, ValueError):
        # 价格列脏数据（非数值）：无法证明是免费，按付费套餐的保守口径处理
        return False
    return monthly <= 0 and yearly <= 0
