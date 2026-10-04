"""共享加权平均 COGS 服务（架构审计 P1-3 / P2-5 抽公共）。

「加权平均 COGS」查询块原先在 5 处复制（各处注释互写「与 XX 同步改」）：
- app/routers/reports.py  _estimate_cogs 内（最完整实现，本模块以它为准）
- app/routers/reports.py  /trends 的 avg_costs 预计算（cutoff 固定 30 天）
- app/routers/reports.py  /monthly 的 avg_costs 预计算（cutoff 60 天）
- app/routers/twin.py     _estimate_cogs_twin
- app/routers/pos.py      _estimate_daily_cogs 的 average_cost_rows
  —— pos.py 同款块待后续接入（本批不动 pos.py，另一 Agent 在改），
  接入时直接改用本模块 weighted_avg_purchase_costs() 即可。

口径清单（与旧 Python 实现逐值一致，勿在改 SQL 时顺手"修正"）：

A. 加权平均兜底均价（weighted_avg_purchase_costs）
   - WHERE: merchant_id = :m AND is_voided = false AND event_type = 'purchase'
            AND unit_cost IS NOT NULL AND product_id IN (:pids)
            AND event_time >= cutoff
   - cutoff = cst_days_ago_bounds_utc(cutoff_days)[0]：近 N 个 CST 业务日的
     起点（naive UTC）。event_time 在 DB 为 naive UTC，日界按 CST 业务日切
     （审计 C4），保持原口径。
   - SELECT product_id, SUM(unit_cost*quantity) AS cost_sum,
            SUM(quantity) AS qty_sum GROUP BY product_id
   - Python 侧：qty_sum > 0 时 avg = float(cost_sum)/float(qty_sum)（float
     除法，与旧实现相同；qty_sum <= 0 的商品不入表，兜底为 0）。
   - QA-15：兜底成本口径为采购量加权平均 sum(qty×unit_cost)/sum(qty)——
     原简单平均 func.avg(unit_cost) 在多批次不同进价时系统性偏离实际成本
     （实测偏差可达 25%）。

B. 记录级 COGS（estimate_cogs，records 已在内存时使用；twin 采用）
   - sale 且 unit_cost 非空 → cogs += abs(quantity) × unit_cost（FIFO 实际成本）
   - refund 且 quantity > 0 且 unit_cost 非空 → cogs -= quantity × unit_cost
     （QA-01：回库退款冲减成本；quantity=0 的不回库退款无成本影响）
   - unit_cost 为空 → unknown_products[pid] 累计净量（sale +abs(q)、refund −q）
   - 存在 unknown 商品时按 A 的加权均价兜底：cogs += 净量 × avg
   - 唯一量化点：返回前 round(cogs, 2)。

C. 窗口 SQL 聚合 COGS（estimate_cogs_for_window，报表端点 SQL 化采用）
   - 与 B 完全同口径，只是把逐行 Python 循环下推为
     GROUP BY product_id 的条件 SUM：exact = SUM(sale|uc 非空: abs(q)×uc)
     − SUM(refund|q>0|uc 非空: q×uc)；unknown 净量同理按 CASE 求和。
   - 汇总仍用 float 累加、返回前 round(cogs, 2)，量化位置与 B 一致。
"""

import uuid
from collections.abc import Collection, Sequence

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import cst_days_ago_bounds_utc
from app.models.inventory import InventoryRecord


def _weighted_avg_cost_columns():
    """QA-15 加权平均兜底均价的 SELECT 列（cost_sum / qty_sum）。"""
    return (
        func.coalesce(func.sum(InventoryRecord.unit_cost * InventoryRecord.quantity), 0).label(
            "cost_sum"
        ),
        func.coalesce(func.sum(InventoryRecord.quantity), 0).label("qty_sum"),
    )


async def weighted_avg_purchase_costs(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    product_ids: Collection[int],
    cutoff_days: int = 30,
) -> dict[int, float]:
    """近 cutoff_days 个 CST 业务日的采购量加权平均成本，按商品返回。

    口径见模块 docstring A 节。product_ids 为空时直接返回空 dict（不查库，
    与旧实现 `if unknown_products:` / `if sale_products:` 守卫等价）。
    """
    ids = set(product_ids)
    if not ids:
        return {}

    cutoff = cst_days_ago_bounds_utc(cutoff_days)[0]
    cost_query = (
        select(InventoryRecord.product_id, *_weighted_avg_cost_columns())
        .where(
            InventoryRecord.merchant_id == merchant_id,
            InventoryRecord.is_voided == False,  # noqa: E712
            InventoryRecord.event_type == "purchase",
            InventoryRecord.unit_cost.isnot(None),
            InventoryRecord.product_id.in_(ids),
            InventoryRecord.event_time >= cutoff,
        )
        .group_by(InventoryRecord.product_id)
    )
    cost_result = await db.execute(cost_query)
    avg_costs: dict[int, float] = {}
    for row in cost_result:
        qty_sum = float(row.qty_sum or 0)
        if qty_sum > 0:
            avg_costs[row.product_id] = float(row.cost_sum or 0) / qty_sum
    return avg_costs


async def estimate_cogs(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    records: Sequence,
    cutoff_days: int = 30,
) -> float:
    """记录级已售成本估算（FIFO unit_cost 优先 + 加权均价兜底 + QA-01 退款冲减）。

    逻辑自 reports._estimate_cogs 原样迁出（最完整的一份实现），口径见模块
    docstring B 节；records 为调用方已按窗口过滤好的 InventoryRecord 序列。
    """
    cogs = 0.0
    unknown_products: dict[int, float] = {}

    for r in records:
        if r.event_type == "sale":
            if r.unit_cost is not None:
                cogs += abs(float(r.quantity)) * float(r.unit_cost)
            else:
                pid = r.product_id
                unknown_products[pid] = unknown_products.get(pid, 0) + abs(float(r.quantity))
        elif r.event_type == "refund":
            # QA-01：回库退款冲减成本（quantity=0 的不回库退款无影响）
            refund_qty = float(r.quantity or 0)
            if refund_qty > 0:
                if r.unit_cost is not None:
                    cogs -= refund_qty * float(r.unit_cost)
                else:
                    pid = r.product_id
                    unknown_products[pid] = unknown_products.get(pid, 0) - refund_qty

    if unknown_products:
        avg_costs = await weighted_avg_purchase_costs(
            db, merchant_id, unknown_products, cutoff_days=cutoff_days
        )
        for pid, qty in unknown_products.items():
            avg_cost = avg_costs.get(pid, 0)
            cogs += qty * avg_cost

    return round(cogs, 2)


async def estimate_cogs_for_window(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    start,
    end=None,
    cutoff_days: int = 30,
) -> float:
    """窗口已售成本（SQL GROUP BY 聚合版，口径与 estimate_cogs 逐值一致）。

    [start, end) 为 naive UTC 半开区间（end=None 表示无上界）；口径见模块
    docstring C 节。报表端点（daily/weekly/monthly）SQL 化后改用本函数，
    避免 select(InventoryRecord) 拉全窗口流水到 Python 逐行累加。
    """
    event_type = InventoryRecord.event_type
    quantity = InventoryRecord.quantity
    unit_cost = InventoryRecord.unit_cost
    restock_refund = func.coalesce(quantity, 0) > 0

    # 与记录级口径逐条对应：sale|uc 非空 → +|q|×uc；refund|q>0|uc 非空 → −q×uc；
    # uc 为空的进 unknown 净量（sale +|q|、回库退款 −q），CASE 命中分支保证
    # 参与乘法的 unit_cost 恒非 NULL，SUM 不会被打成 NULL。
    exact_expr = func.sum(
        case(
            ((event_type == "sale") & unit_cost.isnot(None), func.abs(quantity) * unit_cost),
            (
                (event_type == "refund") & restock_refund & unit_cost.isnot(None),
                -quantity * unit_cost,
            ),
            else_=0,
        )
    )
    unknown_expr = func.sum(
        case(
            ((event_type == "sale") & unit_cost.is_(None), func.abs(quantity)),
            ((event_type == "refund") & restock_refund & unit_cost.is_(None), -quantity),
            else_=0,
        )
    )
    query = (
        select(
            InventoryRecord.product_id,
            exact_expr.label("exact_cogs"),
            unknown_expr.label("unknown_qty"),
        )
        .where(
            InventoryRecord.merchant_id == merchant_id,
            InventoryRecord.is_voided == False,  # noqa: E712
            InventoryRecord.event_type.in_(("sale", "refund")),
            InventoryRecord.event_time >= start,
        )
        .group_by(InventoryRecord.product_id)
    )
    if end is not None:
        query = query.where(InventoryRecord.event_time < end)

    result = await db.execute(query)
    cogs = 0.0
    unknown_products: dict[int, float] = {}
    for row in result:
        cogs += float(row.exact_cogs or 0)
        unknown_qty = float(row.unknown_qty or 0)
        if unknown_qty != 0:
            unknown_products[row.product_id] = unknown_qty

    if unknown_products:
        avg_costs = await weighted_avg_purchase_costs(
            db, merchant_id, unknown_products, cutoff_days=cutoff_days
        )
        for pid, qty in unknown_products.items():
            cogs += qty * avg_costs.get(pid, 0)

    return round(cogs, 2)
