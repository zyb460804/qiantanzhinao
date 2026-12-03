"""跨模块单位换算服务 — 语音 / POS / 库存边界的统一入口。

为什么需要独立服务（而不是各路由各写一份）：
- 采购按「箱/筐/袋」整件入账、销售按「斤/个」零售是菜摊常态，
  换算因子挂在 SKU 上（一箱番茄 20 斤 ≠ 通用一筐 45 斤），
  读取规则（SKU 专属优先 → 商户通用兜底）必须全项目只有一份实现。
- 所有运算走 Decimal（红线 #7：数量/金额禁止 float 累加误差）。

跨代理契约（别路代理按此 import，4 个位置参数签名不得改动）：
    convert_to_base_unit(session, sku_id, quantity, from_unit)
    返回 (换算后数量, 基准单位)；SKU 未配置该换算时返回 None。

A2-05：新增 keyword-only 可选参数 ``sku`` / ``conversions`` 与
``prefetch_conversions``，供 POS 下单循环前批量预取、减少 DB 往返；不传时
逐字走原逻辑，计算口径（Decimal、factor、优先级）完全不变。
"""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select

from app.models.catalog import ProductSKU, UnitConversion


def _to_decimal(quantity: Any) -> Decimal:
    """int/float/str/Decimal → Decimal（str 中转，避免 float 二进制误差）。"""
    if isinstance(quantity, Decimal):
        return quantity
    if isinstance(quantity, bool) or quantity is None:
        raise ValueError(f"数量类型非法: {quantity!r}")
    try:
        return Decimal(str(quantity))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"数量格式非法: {quantity!r}") from exc


async def prefetch_conversions(session, merchant_id):
    """批量预取某商户全部单位换算规则（A2-05 纯读优化）。

    POS 下单进入循环前调用一次，替代循环内 ``convert_to_base_unit`` 逐 item
    的 ``select(UnitConversion)``（每个需换算的行最多 2 次 DB 往返）。只多读
    无关行，换算结果由 ``_select_conversion`` 按与原 SQL 相同的条件/优先级
    在内存里筛选，计算口径不变。
    """
    return (
        (
            await session.execute(
                select(UnitConversion).where(UnitConversion.merchant_id == merchant_id)
            )
        )
        .scalars()
        .all()
    )


def _select_conversion(rows, merchant_id, from_unit, to_unit, sku_id):
    """从预取行里按 convert_to_base_unit 原 SQL 的优先级挑一条（纯内存）。

    条件：merchant_id / from_unit / to_unit 精确匹配；SKU 专属（sku_id 相等）
    优先，无则商户通用（sku_id IS NULL）兜底；同组按 created_at DESC, id DESC
    取最新一条，等价于原 ``ORDER BY ... LIMIT 1``。
    """

    def _latest(candidates):
        exact = [
            r
            for r in candidates
            if r.merchant_id == merchant_id and r.from_unit == from_unit and r.to_unit == to_unit
        ]
        return max(exact, key=lambda c: (c.created_at, c.id), default=None)

    specific = _latest([r for r in rows if r.sku_id == sku_id])
    if specific is not None:
        return specific
    return _latest([r for r in rows if r.sku_id is None])


async def convert_to_base_unit(
    session, sku_id, quantity, from_unit: str, *, sku=None, conversions=None
):
    """返回 (换算后数量, 基准单位)；SKU 未配置该换算时返回 None。Decimal 运算。

    4 个位置参数契约不变（别路代理按此 import）。``sku`` / ``conversions`` 为
    A2-05 新增的 keyword-only 可选预取注入：不传时逐字走原查询逻辑；传入时
    跳过 ``session.get(ProductSKU)`` 与两次 ``select(UnitConversion)``，改用
    预取对象/行按同规则选换算；``amount * factor`` 计算完全一致，只减少 DB
    往返次数，不改变任何金额 / 库存 / 单位换算结果。
    """
    if not isinstance(sku_id, uuid.UUID):
        sku_id = uuid.UUID(str(sku_id))
    unit = (from_unit or "").strip()
    if not unit:
        return None

    if sku is None:
        sku = await session.get(ProductSKU, sku_id)
    if sku is None or not sku.is_active:
        return None

    base_unit = sku.canonical_unit
    amount = _to_decimal(quantity)

    # from_unit 即基准单位：恒等换算，无需任何配置。
    if unit == base_unit:
        return (amount, base_unit)

    if conversions is not None:
        conv = _select_conversion(conversions, sku.merchant_id, unit, base_unit, sku.id)
    else:
        conditions = (
            UnitConversion.merchant_id == sku.merchant_id,
            UnitConversion.from_unit == unit,
            # to_unit 必须落在该 SKU 的账本标准单位上：SKU 以公斤记账时，
            # 一条「筐→斤」换算对它是错方向的配置，不能拿来用。
            UnitConversion.to_unit == base_unit,
        )

        # SKU 专属因子优先（因子随商品不同），商户通用换算兜底（公斤→斤）。
        # uq_unit_conv 对 sku_id IS NULL 不去重（NULLS DISTINCT），通用换算
        # 历史上可能存在多条，取 created_at 最新一条保证结果确定。
        conv = await session.scalar(
            select(UnitConversion)
            .where(*conditions, UnitConversion.sku_id == sku.id)
            .order_by(UnitConversion.created_at.desc(), UnitConversion.id.desc())
            .limit(1)
        )
        if conv is None:
            conv = await session.scalar(
                select(UnitConversion)
                .where(*conditions, UnitConversion.sku_id.is_(None))
                .order_by(UnitConversion.created_at.desc(), UnitConversion.id.desc())
                .limit(1)
            )
    if conv is None:
        return None

    return (amount * Decimal(str(conv.factor)), base_unit)
