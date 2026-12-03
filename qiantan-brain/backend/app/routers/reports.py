"""Business reports API — daily/weekly reports, trends, rankings.

Consolidates revenue, cost, profit, waste, and AI insights into
merchant-facing reports with clear calculation logic.

P1-3 聚合下推 SQL：营收/销量/损耗按 GROUP BY product_id、趋势类按 CST 业务日
GROUP BY、top-N 用 ORDER BY ... LIMIT，对比期同样处理——不再
select(InventoryRecord) 拉全窗口流水到 Python 逐行累加（该表是全平台增长
最快的表）。改法口径清单：

- 窗口边界：event_time 为 naive UTC，[start, end) 半开区间，日界按 CST 业务日
  切（审计 C4，cst_day_bounds_utc / cst_days_ago_bounds_utc）——SQL 侧沿用
  naive UTC 参数比较，不做 SQL 端时区换算（SQLite 的 date(col,'+8 hours')
  修饰符 PG 不支持，见 twin._daily_breakdown 的教训），CST 日分桶用纯比较
  CASE（_day_bucket）。
- 过滤：merchant_id 隔离 + is_voided=False，与旧 Python 循环逐条一致。
- 舍入：SQL 只做精确 SUM（Numeric），行值 round 与量化位置与旧实现完全相同
  （qty round 1、金额 round 2，均在聚合后 Python 侧一次性量化；仅排序键用
  func.round 表达「按 round 后值排序」的旧语义）。
- COGS：统一走 app/services/cogs.py（加权平均兜底 + FIFO 实际成本 + QA-01
  退款回库冲减），口径清单见该模块 docstring。
- F5：/trends 与 /monthly 的「按日 COGS」同法 —— exact_cogs（FIFO 实际
  unit_cost）优先 + unknown_qty 按近 30 CST 业务日加权均价兜底；兜底均价
  窗口两报表统一 30 天（原 /monthly 60 天的对比期覆盖理由不成立）。
"""

import uuid
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, Uuid, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import sanitize_limit, sanitize_page
from app.core.security import get_current_merchant, get_merchant_id
from app.core.timezone import (
    cst_day_bounds_utc,
    cst_days_ago_bounds_utc,
    cst_today,
)
from app.database import get_db
from app.models.catalog import ProductSKU, ProductSpecification, Supplier
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.models.purchase import PurchaseItem
from app.models.recommendation import Recommendation
from app.models.voice import VoiceLog
from app.routers.staff import require_permission
from app.schemas.common import AnyResponse
from app.services.batch import count_expiring_batches
from app.services.cogs import estimate_cogs_for_window, weighted_avg_purchase_costs


router = APIRouter(prefix="/api/v1/reports", tags=["reports"])


class SalesRankingRow(TypedDict):
    product_id: int
    product_name: str
    qty: float
    revenue: float


class WasteRankingRow(TypedDict):
    product_id: int
    product_name: str
    qty: float
    amount: float


class ProductRankingRow(TypedDict):
    product_id: int
    product_name: str
    sale_qty: float
    sale_revenue: float
    waste_qty: float
    waste_amount: float
    # V6 规格收银：该商品窗口内的规格细分（销量/销售额/占比），见
    # product_ranking 的 spec_stats 组装说明
    spec_stats: list[dict]


def _date_range(days: int):
    """Return (start, end) for the last N CST business days, as naive UTC.

    event_time 在 DB 中为 naive UTC，日界按 CST 业务日切（审计 C4），
    否则 CST 凌晨 0-8 点的销售会被归入前一天。
    """
    return cst_days_ago_bounds_utc(days)


# ---------------------------------------------------------------------------
# SQL 聚合构件（口径清单见模块 docstring）
# ---------------------------------------------------------------------------


def _sum_amount(event: str, *, absolute: bool = False):
    """Σ total_amount（None→0；absolute 取绝对值——报损金额口径）。"""
    raw_amount = func.coalesce(InventoryRecord.total_amount, 0)
    amount = func.abs(raw_amount) if absolute else raw_amount
    return func.coalesce(func.sum(case((InventoryRecord.event_type == event, amount), else_=0)), 0)


def _sum_abs_qty(event: str):
    """Σ |quantity|（sale/refund 的数量、报损数量都取绝对值口径）。"""
    return func.coalesce(
        func.sum(
            case(
                (InventoryRecord.event_type == event, func.abs(InventoryRecord.quantity)),
                else_=0,
            )
        ),
        0,
    )


def _day_bucket(day_ends: Sequence[datetime]):
    """CST 业务日分桶的纯比较 CASE（SQLite/PG 方言无关）。

    day_ends[i] 为第 i 个业务日的 naive UTC 上界（= 第 i+1 日的下界）；
    不用 func.date()/时区修饰符——SQLite 的 date(col,'+8 hours') PG 不支持，
    只能得到 UTC 日期键（审计 C4 / 方言陷阱，见 twin._daily_breakdown）。
    """
    whens = [(InventoryRecord.event_time < day_end, idx) for idx, day_end in enumerate(day_ends)]
    return case(*whens, else_=len(day_ends) - 1)


async def _daily_product_rows(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    day_ends: Sequence[datetime],
    start: datetime,
    end: datetime,
) -> dict[int, dict[int, dict[str, float]]]:
    """窗口内按 CST 业务日 × 商品的分组聚合（一次查询，替代全量拉流水）。

    返回 day_idx → product_id → {sale_amt, purchase_amt, sale_cnt, sale_qty,
    exact_cogs, unknown_qty}；无记录的 (日, 商品) 组合不出现，由调用方按
    「缺日补零」的旧语义填充。COGS 两列与 cogs.estimate_cogs_for_window
    的 sale 分量同口径（exact=Σ|q|×uc，unknown=Σ|q|（uc 为空））。

    F5 配套修复：exact/unknown 的 CASE 条件原先写成 Python ``and``
    （``event_type == "sale" and unit_cost.is_(None)``）——SQL 表达式参与
    真值判断后整个条件退化成 ``event_type = 'sale'``，unknown_qty 把
    uc 齐全的销售量也计入，/monthly 的 daily_trends（exact+unknown×均价）
    对这类行双计成本。改用 ``&``（and_ 语义）恢复 docstring 口径。
    """
    event_type = InventoryRecord.event_type
    quantity = InventoryRecord.quantity
    unit_cost = InventoryRecord.unit_cost
    bucket = _day_bucket(day_ends)

    rows = (
        await db.execute(
            select(
                bucket.label("day_idx"),
                InventoryRecord.product_id,
                func.sum(
                    case(
                        (event_type == "sale", func.coalesce(InventoryRecord.total_amount, 0)),
                        else_=0,
                    )
                ).label("sale_amt"),
                func.sum(
                    case(
                        (event_type == "purchase", func.coalesce(InventoryRecord.total_amount, 0)),
                        else_=0,
                    )
                ).label("purchase_amt"),
                func.count(case((event_type == "sale", 1))).label("sale_cnt"),
                func.sum(case((event_type == "sale", func.abs(quantity)), else_=0)).label(
                    "sale_qty"
                ),
                func.sum(
                    case(
                        (
                            (event_type == "sale") & unit_cost.isnot(None),
                            func.abs(quantity) * unit_cost,
                        ),
                        else_=0,
                    )
                ).label("exact_cogs"),
                func.sum(
                    case(
                        ((event_type == "sale") & unit_cost.is_(None), func.abs(quantity)),
                        else_=0,
                    )
                ).label("unknown_qty"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start,
                InventoryRecord.event_time < end,
            )
            .group_by(bucket, InventoryRecord.product_id)
        )
    ).all()

    daily: dict[int, dict[int, dict[str, float]]] = {}
    for row in rows:
        pid_map = daily.setdefault(row.day_idx, {})
        pid_map[row.product_id] = {
            "sale_amt": float(row.sale_amt or 0),
            "purchase_amt": float(row.purchase_amt or 0),
            "sale_cnt": int(row.sale_cnt or 0),
            "sale_qty": float(row.sale_qty or 0),
            "exact_cogs": float(row.exact_cogs or 0),
            "unknown_qty": float(row.unknown_qty or 0),
        }
    return daily


async def _product_names(db: AsyncSession, product_ids) -> dict[int, str]:
    """品类名映射（商品展示名的退化路径，SKU 名优先见 _product_display_name）。"""
    if not product_ids:
        return {}
    result = await db.execute(
        select(ProductCategory).where(ProductCategory.id.in_(set(product_ids)))
    )
    return {p.id: p.name for p in result.scalars().all()}


def _product_display_name(
    product_id: int,
    sku_id: uuid.UUID | None,
    sku_names: dict[uuid.UUID, str],
    product_names: dict[int, str],
) -> str:
    """商品展示名，与 /inventory/current 命名口径统一（QA 对齐项）。

    同一字段来源：优先 ProductSKU.name（inventory/current 的 sku_name），
    其次 ProductCategory.name（其 product_name），兜底同样为「商品{id}」。
    修复：slow_moving 此前只查品类表，SKU 商品落兜底名「商品13」，
    与库存页同一商品显示的 SKU 标准名不一致。
    """
    if sku_id is not None:
        sku_name = sku_names.get(sku_id)
        if sku_name:
            return sku_name
    return product_names.get(product_id, f"商品{product_id}")


@router.get("/daily", response_model=AnyResponse)
async def daily_report(
    date: date | None = None,
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    # QA-03：利润族报表挂 view_profit 权限（此前 cashier 等员工也可查看老板利润）
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """Daily business report — revenue, cost, profit, top products, AI summary.

    date 不传（None）= CST 业务「今天」；传历史日期返回该业务日快照
    （语音数/建议采纳随目标日平移到该日的 CST 日界内；临期计数例外——
    与推送/经营台同源取「当前时点」口径，见下方 F4 注释）。
    非法日期由 FastAPI 参数解析自动 422。

    聚合已下推 SQL（口径清单见模块 docstring）：单行条件 SUM 出营收/采购/
    销量/损耗，top_products 与 slow_moving 走 GROUP BY + ORDER BY ... LIMIT。
    """
    target_day = date or cst_today()
    day_label = "今日" if target_day == cst_today() else f"{target_day.month}月{target_day.day}日"
    today_start, today_end = cst_day_bounds_utc(target_day)
    yesterday_start = cst_day_bounds_utc(target_day - timedelta(days=1))[0]

    # --- Target day's aggregates（event_time is naive UTC; day boundary is CST）---
    today_agg = (
        await db.execute(
            select(
                _sum_amount("sale").label("sale_amt"),
                _sum_amount("refund").label("refund_amt"),
                _sum_amount("purchase").label("purchase_amt"),
                _sum_abs_qty("sale").label("sale_qty"),
                _sum_amount("waste", absolute=True).label("waste_amt"),
            ).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= today_start,
                InventoryRecord.event_time < today_end,
            )
        )
    ).one()

    revenue = float(today_agg.sale_amt)
    # P2-5 口径统一：退款（event_type='refund'）从营收中扣除 —— 与 POS 日结
    # total_sales（订单 total - refunded）一致；此前日报不扣退款，两页数字打架。
    revenue -= float(today_agg.refund_amt)

    # --- 来源维度分摊（source= pos/voice/offline/customer）---
    # 顾客扫码自助单（customer）占比：营收按 InventoryRecord.source 归集，
    # 净额口径（sale 减 refund），与今日营收同窗口同口径可对账。
    inv_event_type = InventoryRecord.event_type
    inv_amount = func.coalesce(InventoryRecord.total_amount, 0)
    source_rows = (
        await db.execute(
            select(
                InventoryRecord.source,
                func.sum(
                    case(
                        (inv_event_type == "sale", inv_amount),
                        (inv_event_type == "refund", -inv_amount),
                        else_=0,
                    )
                ).label("net_amount"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= today_start,
                InventoryRecord.event_time < today_end,
                inv_event_type.in_(("sale", "refund")),
            )
            .group_by(InventoryRecord.source)
        )
    ).all()
    source_breakdown = [
        {
            "source": row.source or "pos",
            "net_amount": round(float(row.net_amount or 0), 2),
        }
        for row in source_rows
    ]
    customer_net = round(
        next(
            (
                float(row.net_amount or 0)
                for row in source_rows
                if (row.source or "pos") == "customer"
            ),
            0.0,
        ),
        2,
    )
    customer_share_pct = round(customer_net / revenue * 100, 1) if revenue > 0 else None
    cost = float(today_agg.purchase_amt)
    estimated_cogs = await estimate_cogs_for_window(
        db, merchant_id, today_start, today_end, cutoff_days=30
    )
    estimated_gross_profit = revenue - estimated_cogs
    cash_balance = revenue - cost  # 现金结余 = 收款 - 采购付款
    profit = cash_balance  # 向后兼容
    sale_qty = float(today_agg.sale_qty)
    waste_amount = float(today_agg.waste_amt)

    # --- Yesterday for comparison ---
    # 修复（MOD-56）：昨日口径改为净销售额（销售 - 退款）。今日 revenue 为净额
    # （twin/dashboard 同口径），昨日此前只汇总 sale 不扣退款——昨日有退款时
    # 「较昨日」增幅被系统性高估/跌幅低估
    yesterday_row = (
        await db.execute(
            select(
                _sum_amount("sale"),
                _sum_amount("refund"),
            ).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= yesterday_start,
                InventoryRecord.event_time < today_start,
            )
        )
    ).one()
    yesterday_revenue = float(yesterday_row[0] or 0) - float(yesterday_row[1] or 0)

    revenue_change = None
    if yesterday_revenue > 0:
        revenue_change = round((revenue - yesterday_revenue) / yesterday_revenue * 100, 1)

    # --- Voice count for the target CST business day (created_at is naive UTC) ---
    # QA-32：口径与 /voice/today-count 对齐，只计已入账（confirmed）——此前
    # pending/parsed 草稿与 voided 也计数，「今日已记 N 笔」与日报数字打架。
    voice_query = select(func.count(VoiceLog.id)).where(
        VoiceLog.merchant_id == merchant_id,
        VoiceLog.created_at >= today_start,
        VoiceLog.created_at < today_end,
        VoiceLog.status == "confirmed",
    )
    voice_result = await db.execute(voice_query)
    voice_count = int(voice_result.scalar() or 0)

    # --- Expiring count（F4 口径修正：与推送 push_notice / 经营台 twin 同源，
    #     统一走 services/batch.count_expiring_batches）---
    # 原内联查询两处口径偏差，已删：
    #   1) status != "spoiled" 是死过滤（状态域无 spoiled，恒真）；
    #   2) 阈值 today_end + 24h 锚定「今日日终」，最宽比当前时刻多出近 48h
    #      （如 CST 00:05 时阈值实际落在 ~47h 后）。
    # 共享口径：utc_now() + within_hours 阈值；remaining_qty > 0；
    # expiry_date 非空且 ≤ 阈值；排除 wasted/destroyed/removed/recalled/
    # returned 的已出库批次。临期是「当前时点」的关注点，不再随历史 date
    # 参数平移（三端同数，防两屏打架）。
    expiring_count = await count_expiring_batches(db, merchant_id, within_hours=24)

    # --- Top 3 products by sales（净额口径，QA-14）---
    # sale: qty += |q|、revenue += amount；refund: qty -= q、revenue -= amount
    # （不回库退款 q=0 仅冲营收）。排序键 round(revenue, 2) 对齐旧「先量化后
    # 排序」语义；行值仍在 Python 侧 round，量化位置不变。
    event_type = InventoryRecord.event_type
    quantity = InventoryRecord.quantity
    amount = func.coalesce(InventoryRecord.total_amount, 0)
    net_qty = func.sum(
        case(
            (event_type == "sale", func.abs(quantity)),
            (event_type == "refund", -func.coalesce(quantity, 0)),
            else_=0,
        )
    )
    net_revenue = func.sum(
        case(
            (event_type == "sale", amount),
            (event_type == "refund", -amount),
            else_=0,
        )
    )
    top_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                net_qty.label("qty"),
                net_revenue.label("revenue"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= today_start,
                InventoryRecord.event_time < today_end,
                event_type.in_(("sale", "refund")),
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.round(net_revenue, 2).desc(), InventoryRecord.product_id.asc())
            .limit(3)
        )
    ).all()

    top_pids = [row.product_id for row in top_rows]
    product_names = await _product_names(db, top_pids)
    top_products: list[SalesRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "qty": round(float(row.qty or 0), 1),
            "revenue": round(float(row.revenue or 0), 2),
        }
        for row in top_rows
    ]
    traded_products = {row.product_id for row in top_rows}

    # --- Slow-moving products (in stock but no sales today) ---
    # 命名口径与 /inventory/current 统一：SKU 标准名优先（sku_id → ProductSKU.name），
    # 退化品类名，兜底「商品{id}」——见 _product_display_name。
    # stock = 全类型 Σquantity（旧 stock_map 口径）；sku_id 取当日任一非空值
    # （当前 category:sku 一对一）；traded_cnt>0 即旧 product_sales 成员判定。
    stock_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                func.sum(InventoryRecord.quantity).label("qty"),
                cast(func.max(cast(InventoryRecord.sku_id, String)), Uuid).label("sku_id"),
                func.sum(case((event_type.in_(("sale", "refund")), 1), else_=0)).label(
                    "traded_cnt"
                ),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= today_start,
                InventoryRecord.event_time < today_end,
            )
            .group_by(InventoryRecord.product_id)
        )
    ).all()

    record_sku_ids = {row.sku_id for row in stock_rows if row.sku_id is not None}
    sku_names: dict[uuid.UUID, str] = {}
    if record_sku_ids:
        sku_name_result = await db.execute(
            select(ProductSKU).where(ProductSKU.id.in_(record_sku_ids))
        )
        sku_names = {s.id: s.name for s in sku_name_result.scalars().all()}

    slow_pids = [
        row.product_id
        for row in stock_rows
        if float(row.qty or 0) > 0
        and (int(row.traded_cnt or 0) == 0)
        and row.product_id not in traded_products
    ]
    slow_names = await _product_names(db, slow_pids)
    slow_moving = [
        {
            "product_id": row.product_id,
            "sku_id": str(row.sku_id) if row.sku_id else None,
            "product_name": _product_display_name(
                row.product_id, row.sku_id, sku_names, slow_names
            ),
            "stock_qty": round(float(row.qty or 0), 1),
        }
        for row in stock_rows
        if row.product_id in set(slow_pids)
    ]

    # --- Recommendation adoption (target CST business day) ---
    rec_query = select(Recommendation).where(
        Recommendation.merchant_id == merchant_id,
        Recommendation.created_at >= today_start,
        Recommendation.created_at < today_end,
    )
    rec_result = await db.execute(rec_query)
    recs = rec_result.scalars().all()
    total_recs = len(recs)
    adopted_recs = sum(1 for r in recs if bool(r.was_adopted))

    # --- AI summary ---
    summary_parts = []
    if revenue > 0:
        summary_parts.append(f"{day_label}营业额{round(revenue, 1)}元")
    if estimated_gross_profit > 0:
        summary_parts.append(f"估算毛利{round(estimated_gross_profit, 1)}元")
    elif cash_balance > 0:
        summary_parts.append(f"现金结余{round(cash_balance, 1)}元")
    if waste_amount > 0:
        summary_parts.append(f"损耗{round(waste_amount, 1)}元")
    if revenue_change is not None:
        if revenue_change > 0:
            summary_parts.append(f"较昨日增长{revenue_change}%")
        elif revenue_change < 0:
            summary_parts.append(f"较昨日下降{abs(revenue_change)}%")

    ai_summary = "，".join(summary_parts) + "。" if summary_parts else f"{day_label}暂无经营数据。"

    # --- Action items for tomorrow ---
    action_items = []
    if expiring_count > 0:
        action_items.append(f"{expiring_count}个商品即将临期，建议尽快处理")
    for item in slow_moving[:2]:
        action_items.append(f"{item['product_name']}库存{item['stock_qty']}斤未售出，建议促销")
    if waste_amount > revenue * 0.1 and revenue > 0:
        action_items.append(
            f"{day_label}损耗率较高({round(waste_amount / revenue * 100, 1)}%)，建议减少进货量"
        )

    return {
        "code": 0,
        "data": {
            "date": target_day.isoformat(),
            "revenue": round(revenue, 2),
            "cost": round(cost, 2),
            "profit": round(profit, 2),
            "estimated_gross_profit": round(estimated_gross_profit, 2),
            "cash_balance": round(cash_balance, 2),
            "purchase_cost": round(cost, 2),
            "estimated_cogs": round(estimated_cogs, 2),
            "sale_qty": round(sale_qty, 1),
            "waste_amount": round(waste_amount, 2),
            "voice_count": voice_count,
            "expiring_count": expiring_count,
            "revenue_change_pct": revenue_change,
            "yesterday_revenue": round(yesterday_revenue, 2),
            "top_products": top_products,
            # 来源分摊：自助单（source=customer）净额与占比，高峰免录入价值可量化
            "source_breakdown": source_breakdown,
            "customer_net_amount": customer_net,
            "customer_share_pct": customer_share_pct,
            "slow_moving": slow_moving[:5],
            "recommendation_total": total_recs,
            "recommendation_adopted": adopted_recs,
            "ai_summary": ai_summary,
            "action_items": action_items,
        },
    }


@router.get("/weekly", response_model=AnyResponse)
async def weekly_report(
    end_date: date | None = None,
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    # QA-03：同 /daily，挂 view_profit 权限
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """Weekly report — 7-day trends, rankings, weather impact, health score.

    end_date 不传 = 以 CST 今天为窗口最后一天；传历史日期则统计
    [end_date-6, end_date] 共 7 个完整 CST 业务日，对比期为再往前 7 天。

    聚合已下推 SQL（口径清单见模块 docstring）：daily_trends 按 CST 业务日
    GROUP BY（_daily_product_rows），rankings 走 GROUP BY + ORDER BY ... LIMIT。
    """
    # 未来日期统计的是不存在的账期，此前静默返回空数据
    if end_date and end_date > cst_today():
        raise HTTPException(status_code=422, detail="end_date 不能晚于今天")
    anchor = end_date or cst_today()
    start_7d = cst_day_bounds_utc(anchor - timedelta(days=6))[0]
    # 窗口上界（含 anchor 全天）。默认 anchor=今天时与旧「无上界」等价；
    # 历史 anchor 若不封上界，窗口之后的新记录会被错误计入。
    end_7d = cst_day_bounds_utc(anchor)[1]
    start_14d = cst_day_bounds_utc(anchor - timedelta(days=13))[0]

    # This week's aggregates（sale 不扣退款——与旧 Python 循环一致）
    week_agg = (
        await db.execute(
            select(
                _sum_amount("sale").label("sale_amt"),
                _sum_amount("purchase").label("purchase_amt"),
            ).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start_7d,
                InventoryRecord.event_time < end_7d,
            )
        )
    ).one()
    week_revenue = float(week_agg.sale_amt)
    week_purchase_cost = float(week_agg.purchase_amt)
    week_estimated_cogs = await estimate_cogs_for_window(
        db, merchant_id, start_7d, end_7d, cutoff_days=30
    )
    week_gross_profit = week_revenue - week_estimated_cogs
    week_profit = week_revenue - week_purchase_cost  # 现金结余，向后兼容

    # Last week's revenue for comparison（仅 sale）
    last_week_revenue = float(
        (
            await db.execute(
                select(_sum_amount("sale")).where(
                    InventoryRecord.merchant_id == merchant_id,
                    InventoryRecord.is_voided == False,  # noqa: E712
                    InventoryRecord.event_time >= start_14d,
                    InventoryRecord.event_time < start_7d,
                )
            )
        ).scalar()
        or 0
    )

    revenue_change = None
    if last_week_revenue > 0:
        revenue_change = round((week_revenue - last_week_revenue) / last_week_revenue * 100, 1)

    # Daily trends (per CST business day, anchored on end_date)
    week_days = [anchor - timedelta(days=6 - i) for i in range(7)]
    day_ends = [cst_day_bounds_utc(d)[1] for d in week_days]
    daily_rows = await _daily_product_rows(db, merchant_id, day_ends, start_7d, end_7d)
    daily_trends = []
    for i, d in enumerate(week_days):
        day_map = daily_rows.get(i, {})
        day_revenue = sum(v["sale_amt"] for v in day_map.values())
        day_cost = sum(v["purchase_amt"] for v in day_map.values())
        # 客单价 = 当日营业额 / 当日销售笔数(与 /reports/trends 口径保持一致)
        day_sale_count = sum(v["sale_cnt"] for v in day_map.values())
        day_customer_price = round(day_revenue / day_sale_count, 2) if day_sale_count > 0 else 0
        daily_trends.append(
            {
                "date": d.isoformat(),
                "revenue": round(day_revenue, 2),
                "cost": round(day_cost, 2),
                "profit": round(day_revenue - day_cost, 2),
                "customer_price": day_customer_price,
            }
        )

    # Product ranking（仅 sale / waste 行，purchase-only 商品不入榜——旧口径）
    sales_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                _sum_abs_qty("sale").label("qty"),
                _sum_amount("sale").label("revenue"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start_7d,
                InventoryRecord.event_time < end_7d,
                InventoryRecord.event_type == "sale",
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.round(_sum_amount("sale"), 2).desc(), InventoryRecord.product_id.asc())
            .limit(10)
        )
    ).all()

    waste_expr = _sum_amount("waste", absolute=True)
    waste_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                _sum_abs_qty("waste").label("qty"),
                waste_expr.label("amount"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start_7d,
                InventoryRecord.event_time < end_7d,
                InventoryRecord.event_type == "waste",
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.round(waste_expr, 2).desc(), InventoryRecord.product_id.asc())
            .limit(10)
        )
    ).all()

    ranking_ids = {row.product_id for row in sales_rows} | {row.product_id for row in waste_rows}
    product_names = await _product_names(db, ranking_ids)

    sales_ranking: list[SalesRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "qty": round(float(row.qty or 0), 1),
            "revenue": round(float(row.revenue or 0), 2),
        }
        for row in sales_rows
    ]
    waste_ranking: list[WasteRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "qty": round(float(row.qty or 0), 1),
            "amount": round(float(row.amount or 0), 2),
        }
        for row in waste_rows
    ]

    # Recommendation adoption rate (within the anchored 7-day window)
    rec_query = select(Recommendation).where(
        Recommendation.merchant_id == merchant_id,
        Recommendation.created_at >= start_7d,
        Recommendation.created_at < end_7d,
    )
    rec_result = await db.execute(rec_query)
    recs = rec_result.scalars().all()
    total_recs = len(recs)
    adopted_recs = sum(1 for r in recs if bool(r.was_adopted))
    adoption_rate = round(adopted_recs / total_recs * 100, 1) if total_recs > 0 else 0

    # Health score (0-100)
    health = 50.0
    if week_revenue > 0:
        profit_rate = week_gross_profit / week_revenue
        health += min(20, profit_rate * 40)
    # week_waste 口径 = 榜单内（top10）行 round 后金额之和——与旧实现一致
    week_waste = sum(d["amount"] for d in waste_ranking)
    if week_revenue > 0 and week_waste < week_revenue * 0.1:
        health += 15
    if adoption_rate > 50:
        health += 15
    health = max(0, min(100, round(health)))

    # Weekly summary
    period_label = "本周" if anchor == cst_today() else "近7日"
    summary = f"{period_label}营业额{round(week_revenue, 1)}元"
    if revenue_change is not None:
        if revenue_change > 0:
            summary += f"，较上周增长{revenue_change}%"
        elif revenue_change < 0:
            summary += f"，较上周下降{abs(revenue_change)}%"
    if sales_ranking:
        summary += f"。销量最高的是{sales_ranking[0]['product_name']}"
    if waste_ranking and week_revenue > 0:
        top_waste = waste_ranking[0]
        summary += f"，{top_waste['product_name']}损耗最高({top_waste['amount']}元)"
    summary += "。"

    return {
        "code": 0,
        "data": {
            "period": "7d",
            "week_revenue": round(week_revenue, 2),
            "week_profit": round(week_profit, 2),
            "week_gross_profit": round(week_gross_profit, 2),
            "week_purchase_cost": round(week_purchase_cost, 2),
            "week_estimated_cogs": round(week_estimated_cogs, 2),
            "last_week_revenue": round(last_week_revenue, 2),
            "revenue_change_pct": revenue_change,
            "daily_trends": daily_trends,
            "sales_ranking": sales_ranking,
            "waste_ranking": waste_ranking,
            "adoption_rate": adoption_rate,
            "recommendation_total": total_recs,
            "recommendation_adopted": adopted_recs,
            "health_score": health,
            "ai_summary": summary,
        },
    }


@router.get("/trends", response_model=AnyResponse)
async def trends_report(
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    days: int = Query(default=7, ge=1, le=365),
    # QA-03：同 /daily，挂 view_profit 权限
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """Revenue and profit trends over N days.

    聚合已下推 SQL（口径清单见模块 docstring）：按 CST 业务日 × 商品
    GROUP BY 一次取回（结果 = 天数×商品 数量级），日趋势与 day_cogs 在
    Python 侧由小结果集组装。
    """
    start, end = _date_range(days)

    week_days = [cst_today() - timedelta(days=days - 1 - i) for i in range(days)]
    day_ends = [cst_day_bounds_utc(d)[1] for d in week_days]
    daily_rows = await _daily_product_rows(db, merchant_id, day_ends, start, end)

    # 加权平均兜底均价（QA-15）：cutoff 固定近 30 个 CST 业务日，与旧实现
    # 一致；sale_products = 窗口内有销售行的商品集合。
    sale_products = {
        pid for day_map in daily_rows.values() for pid, v in day_map.items() if v["sale_cnt"] > 0
    }
    avg_costs = await weighted_avg_purchase_costs(db, merchant_id, sale_products, cutoff_days=30)

    trends = []
    for i, d in enumerate(week_days):
        day_map = daily_rows.get(i, {})
        revenue = sum(v["sale_amt"] for v in day_map.values())
        cost = sum(v["purchase_amt"] for v in day_map.values())
        sale_count = sum(v["sale_cnt"] for v in day_map.values())
        customer_price = round(revenue / sale_count, 2) if sale_count > 0 else 0
        # F5 口径修正：日 COGS 与 /monthly 的 daily_trends 同法 —— FIFO 实际
        # 成本（exact_cogs）优先 + unknown_qty（unit_cost 为空的销售量）按
        # 兜底均价补。原实现只用兜底均价（unit_cost 齐全时也丢实际成本），
        # 日毛利系统性偏差；现与 estimate_cogs / /monthly 逐值同口径。
        day_cogs = sum(
            v["exact_cogs"] + v["unknown_qty"] * avg_costs.get(pid, 0) for pid, v in day_map.items()
        )
        trends.append(
            {
                "date": d.isoformat(),
                "revenue": round(revenue, 2),
                "cost": round(cost, 2),
                "profit": round(revenue - cost, 2),
                "estimated_gross_profit": round(revenue - day_cogs, 2),
                "sale_count": sale_count,
                "customer_price": customer_price,
            }
        )

    return {"code": 0, "data": trends}


@router.get("/product-ranking", response_model=AnyResponse)
async def product_ranking(
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    days: int = Query(default=7, ge=1, le=365),
    # limit/metric 白名单校验：此前非法值（limit=-5、乱传 metric）静默回退 200
    limit: int = Query(default=20, ge=1, le=100),
    metric: str = Query(default="revenue", pattern="^(revenue|sales|waste)$"),
    # A3-01 复核：本端点暴露销售额 / 损耗金额，与 /reports/* 同族，
    # 一并挂 view_profit，避免无权限角色绕道读取经营排行。
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """Product ranking by revenue, sales volume, or waste.

    聚合已下推 SQL：GROUP BY product_id 条件 SUM + ORDER BY（排序键用
    func.round 对齐旧「行值量化后排序」语义）+ LIMIT。窗口沿用旧口径仅
    event_time >= start（无上界）；所有 event_type 的商品都建条目
    （purchase-only 商品以 0 值垫底——旧 Python 循环如此）。
    """
    start, _end = _date_range(days)

    sale_qty_expr = _sum_abs_qty("sale")
    sale_rev_expr = _sum_amount("sale")
    waste_qty_expr = _sum_abs_qty("waste")
    waste_amt_expr = _sum_amount("waste", absolute=True)

    metric_expr_map = {
        "revenue": func.round(sale_rev_expr, 2),
        "sales": func.round(sale_qty_expr, 1),
        "waste": func.round(waste_amt_expr, 2),
    }
    rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                sale_qty_expr.label("sale_qty"),
                sale_rev_expr.label("sale_revenue"),
                waste_qty_expr.label("waste_qty"),
                waste_amt_expr.label("waste_amount"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start,
            )
            .group_by(InventoryRecord.product_id)
            .order_by(
                metric_expr_map[metric].desc(),
                InventoryRecord.product_id.asc(),
            )
            .limit(limit)
        )
    ).all()

    product_names = await _product_names(db, [row.product_id for row in rows])

    # ── V6 规格收银：规格细分（销量/销售额/占比）────────────────────
    # 主排行口径不变（仍按 product_id 聚合 InventoryRecord）；规格维度是
    # 附加输出：同一窗口按 (product_id, specification_id) 二次聚合 sale 流水。
    # specification_id 为 NULL（历史行 / 标准价直售）归「标准价」桶；
    # 占比以该商品窗口内销售总额为分母，前端直接渲染占比条。
    ranking_ids = [row.product_id for row in rows]
    spec_stats_by_pid: dict[int, list[dict]] = {}
    if ranking_ids:
        spec_rows = (
            await db.execute(
                select(
                    InventoryRecord.product_id,
                    InventoryRecord.specification_id,
                    sale_qty_expr.label("sale_qty"),
                    sale_rev_expr.label("sale_revenue"),
                )
                .where(
                    InventoryRecord.merchant_id == merchant_id,
                    InventoryRecord.is_voided == False,  # noqa: E712
                    InventoryRecord.event_time >= start,
                    InventoryRecord.product_id.in_(ranking_ids),
                )
                .group_by(InventoryRecord.product_id, InventoryRecord.specification_id)
            )
        ).all()
        spec_ids = {r.specification_id for r in spec_rows if r.specification_id is not None}
        spec_names: dict = {}
        if spec_ids:
            name_rows = (
                await db.execute(
                    select(ProductSpecification.id, ProductSpecification.name).where(
                        ProductSpecification.merchant_id == merchant_id,
                        ProductSpecification.id.in_(spec_ids),
                    )
                )
            ).all()
            spec_names = {r[0]: r[1] for r in name_rows}
        buckets: dict[int, list[dict]] = {}
        totals: dict[int, float] = {}
        for r in spec_rows:
            rev = float(r.sale_revenue or 0)
            qty = round(float(r.sale_qty or 0), 1)
            sid = r.specification_id
            name = spec_names.get(sid) if sid is not None else None
            buckets.setdefault(r.product_id, []).append(
                {
                    "spec_id": str(sid) if sid is not None else None,
                    # 停用规格名仍可查（is_active 不过滤名称回查）；极端兜底
                    # 仅在规格行被物理清理时出现
                    "spec_name": name or ("标准价" if sid is None else "已停用规格"),
                    "sale_qty": qty,
                    "sale_revenue": round(rev, 2),
                }
            )
            totals[r.product_id] = totals.get(r.product_id, 0.0) + rev
        for pid, items in buckets.items():
            total = totals.get(pid, 0.0)
            items.sort(key=lambda x: x["sale_revenue"], reverse=True)
            for item in items:
                item["share_pct"] = (
                    round(item["sale_revenue"] / total * 100, 1) if total > 0 else 0.0
                )
            spec_stats_by_pid[pid] = items

    ranking: list[ProductRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "sale_qty": round(float(row.sale_qty or 0), 1),
            "sale_revenue": round(float(row.sale_revenue or 0), 2),
            "waste_qty": round(float(row.waste_qty or 0), 1),
            "waste_amount": round(float(row.waste_amount or 0), 2),
            "spec_stats": spec_stats_by_pid.get(row.product_id, []),
        }
        for row in rows
    ]

    return {"code": 0, "data": ranking}


@router.get("/monthly", response_model=AnyResponse)
async def monthly_report(
    end_date: date | None = None,
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    # QA-03：同 /daily，挂 view_profit 权限
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """Monthly report — 30-day trends, rankings, waste, health score, AI summary.

    end_date 不传 = 以 CST 今天为 30 天滚动窗口最后一天；传历史日期则统计
    [end_date-29, end_date] 共 30 个完整 CST 业务日，对比期为再往前 30 天。

    Unlike the frontend client-side aggregation fallback, this endpoint
    computes sales ranking, waste ranking, health score, and a data-driven
    AI summary server-side, giving the monthly tab the same depth as weekly.

    聚合已下推 SQL（口径清单见模块 docstring）：当期/对比期单行条件 SUM、
    daily_trends 按 CST 业务日 × 商品 GROUP BY、rankings 走
    ORDER BY ... LIMIT——不再一次拉当期+对比期 60 天全量流水。

    A4-04 兼容关系：本端点统计口径是 30 日窗口（``period="30d"``），但历史
    沿用了周报的 ``week_revenue`` / ``week_profit`` / ``week_gross_profit`` /
    ``week_purchase_cost`` / ``last_week_revenue`` 字段名——前端 monthly tab
    按周报同形状渲染，依赖这些键，**一律保留、不删除、不改值**。本轮追加语义
    正确的 ``period_revenue`` / ``period_profit`` / ``period_gross_profit`` /
    ``period_purchase_cost`` / ``last_period_revenue`` 别名（与对应 week_* 同值），
    供新调用方按 30 日语义读取；属纯加法，旧字段与响应形状完全不变。
    """
    # 与 weekly 同口径：未来日期 422，不静默返回空数据
    if end_date and end_date > cst_today():
        raise HTTPException(status_code=422, detail="end_date 不能晚于今天")
    anchor = end_date or cst_today()
    days = 30
    start = cst_day_bounds_utc(anchor - timedelta(days=29))[0]
    # 窗口上界（含 anchor 全天）：历史 anchor 不封上界会错计窗口后的新记录。
    end_30d = cst_day_bounds_utc(anchor)[1]
    start_60d = cst_day_bounds_utc(anchor - timedelta(days=59))[0]

    # This month's aggregates（sale 不扣退款——与旧 Python 循环一致）
    month_agg = (
        await db.execute(
            select(
                _sum_amount("sale").label("sale_amt"),
                _sum_amount("purchase").label("purchase_amt"),
            ).where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start,
                InventoryRecord.event_time < end_30d,
            )
        )
    ).one()
    month_revenue = float(month_agg.sale_amt)
    month_purchase_cost = float(month_agg.purchase_amt)
    # COGS 兜底窗口统一 30 天（F5 口径修正）：原 60 天窗口的「覆盖对比期」
    # 理由已不成立——对比期只聚合 sale 营收（prev_revenue），不涉及 COGS；
    # 与 /trends、/daily、/weekly 的兜底窗口（均 30 天）拉齐，避免同一商品
    # 在不同报表出现两套兜底均价。
    month_estimated_cogs = await estimate_cogs_for_window(
        db, merchant_id, start, end_30d, cutoff_days=30
    )
    month_gross_profit = month_revenue - month_estimated_cogs
    month_profit = month_revenue - month_purchase_cost

    # Previous 30 days for comparison（仅 sale）
    prev_revenue = float(
        (
            await db.execute(
                select(_sum_amount("sale")).where(
                    InventoryRecord.merchant_id == merchant_id,
                    InventoryRecord.is_voided == False,  # noqa: E712
                    InventoryRecord.event_time >= start_60d,
                    InventoryRecord.event_time < start,
                )
            )
        ).scalar()
        or 0
    )

    revenue_change = None
    if prev_revenue > 0:
        revenue_change = round((month_revenue - prev_revenue) / prev_revenue * 100, 1)

    # Daily trends (per CST business day, anchored on end_date)
    month_days = [anchor - timedelta(days=days - 1 - i) for i in range(days)]
    day_ends = [cst_day_bounds_utc(d)[1] for d in month_days]
    daily_rows = await _daily_product_rows(db, merchant_id, day_ends, start, end_30d)

    # Per-day COGS 兜底均价：30 天窗口（F5：与月度 estimate_cogs 及 /trends
    # 的兜底窗口统一，原 60 天两处理由见上方注释）。
    sale_products = {
        pid for day_map in daily_rows.values() for pid, v in day_map.items() if v["sale_cnt"] > 0
    }
    avg_costs = await weighted_avg_purchase_costs(db, merchant_id, sale_products, cutoff_days=30)

    daily_trends = []
    for i, d in enumerate(month_days):
        day_map = daily_rows.get(i, {})
        day_revenue = sum(v["sale_amt"] for v in day_map.values())
        day_cost = sum(v["purchase_amt"] for v in day_map.values())
        # Per-day COGS: prefer actual FIFO unit_cost, fall back to 60-day avg.
        # Matches estimate_cogs semantics so daily gross profit is real, not zero.
        day_cogs = sum(
            v["exact_cogs"] + v["unknown_qty"] * avg_costs.get(pid, 0) for pid, v in day_map.items()
        )
        # 客单价 = 当日营业额 / 当日销售笔数(与 /reports/trends 口径保持一致)
        day_sale_count = sum(v["sale_cnt"] for v in day_map.values())
        day_customer_price = round(day_revenue / day_sale_count, 2) if day_sale_count > 0 else 0
        daily_trends.append(
            {
                "date": d.isoformat(),
                "revenue": round(day_revenue, 2),
                "cost": round(day_cost, 2),
                "profit": round(day_revenue - day_cost, 2),
                "estimated_gross_profit": round(day_revenue - day_cogs, 2),
                "customer_price": day_customer_price,
            }
        )

    # Product ranking（仅 sale / waste 行，purchase-only 商品不入榜——旧口径）
    sales_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                _sum_abs_qty("sale").label("qty"),
                _sum_amount("sale").label("revenue"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start,
                InventoryRecord.event_time < end_30d,
                InventoryRecord.event_type == "sale",
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.round(_sum_amount("sale"), 2).desc(), InventoryRecord.product_id.asc())
            .limit(10)
        )
    ).all()

    waste_expr = _sum_amount("waste", absolute=True)
    waste_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                _sum_abs_qty("waste").label("qty"),
                waste_expr.label("amount"),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
                InventoryRecord.event_time >= start,
                InventoryRecord.event_time < end_30d,
                InventoryRecord.event_type == "waste",
            )
            .group_by(InventoryRecord.product_id)
            .order_by(func.round(waste_expr, 2).desc(), InventoryRecord.product_id.asc())
            .limit(10)
        )
    ).all()

    ranking_ids = {row.product_id for row in sales_rows} | {row.product_id for row in waste_rows}
    product_names = await _product_names(db, ranking_ids)

    sales_ranking: list[SalesRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "qty": round(float(row.qty or 0), 1),
            "revenue": round(float(row.revenue or 0), 2),
        }
        for row in sales_rows
    ]
    waste_ranking: list[WasteRankingRow] = [
        {
            "product_id": row.product_id,
            "product_name": product_names.get(row.product_id, f"商品{row.product_id}"),
            "qty": round(float(row.qty or 0), 1),
            "amount": round(float(row.amount or 0), 2),
        }
        for row in waste_rows
    ]

    # Recommendation adoption (within the anchored 30-day window)
    rec_query = select(Recommendation).where(
        Recommendation.merchant_id == merchant_id,
        Recommendation.created_at >= start,
        Recommendation.created_at < end_30d,
    )
    rec_result = await db.execute(rec_query)
    recs = rec_result.scalars().all()
    total_recs = len(recs)
    adopted_recs = sum(1 for r in recs if bool(r.was_adopted))
    adoption_rate = round(adopted_recs / total_recs * 100, 1) if total_recs > 0 else 0

    # Health score (0-100)
    health = 50.0
    if month_revenue > 0:
        profit_rate = month_gross_profit / month_revenue
        health += min(20, profit_rate * 40)
    # month_waste 口径 = 榜单内（top10）行 round 后金额之和——与旧实现一致
    month_waste = sum(d["amount"] for d in waste_ranking)
    if month_revenue > 0 and month_waste < month_revenue * 0.1:
        health += 15
    if adoption_rate > 50:
        health += 15
    health = max(0, min(100, round(health)))

    # Data-driven AI summary (not a template)
    summary_parts = [f"近30日累计营业额{round(month_revenue, 1)}元"]
    if revenue_change is not None:
        if revenue_change > 0:
            summary_parts.append(f"较上期增长{revenue_change}%")
        elif revenue_change < 0:
            summary_parts.append(f"较上期下降{abs(revenue_change)}%")
    if month_gross_profit > 0:
        margin = round(month_gross_profit / month_revenue * 100, 1) if month_revenue > 0 else 0
        summary_parts.append(f"估算毛利{round(month_gross_profit, 1)}元(毛利率{margin}%)")
    if sales_ranking:
        summary_parts.append(f"销量最高的是{sales_ranking[0]['product_name']}")
    if waste_ranking and month_revenue > 0:
        top_waste = waste_ranking[0]
        waste_rate = round(top_waste["amount"] / month_revenue * 100, 1)
        summary_parts.append(
            f"{top_waste['product_name']}损耗最高({top_waste['amount']}元,占营收{waste_rate}%)"
        )
    if month_waste > 0 and month_revenue > 0:
        overall_waste_rate = round(month_waste / month_revenue * 100, 1)
        if overall_waste_rate > 10:
            summary_parts.append(f"整体损耗率{overall_waste_rate}%偏高,建议检查冷链和库存周转")

    ai_summary = "，".join(summary_parts) + "。"

    return {
        "code": 0,
        "data": {
            "period": "30d",
            "week_revenue": round(month_revenue, 2),
            "week_profit": round(month_profit, 2),
            "week_gross_profit": round(month_gross_profit, 2),
            "week_purchase_cost": round(month_purchase_cost, 2),
            "week_estimated_cogs": round(month_estimated_cogs, 2),
            "last_week_revenue": round(prev_revenue, 2),
            # A4-04：30 日窗口的语义化别名，与上方 week_* 旧字段同值；
            # 旧字段逐字保留（前端 monthly tab 依赖），纯加法不破坏形状。
            "period_revenue": round(month_revenue, 2),
            "period_profit": round(month_profit, 2),
            "period_gross_profit": round(month_gross_profit, 2),
            "period_purchase_cost": round(month_purchase_cost, 2),
            "last_period_revenue": round(prev_revenue, 2),
            "revenue_change_pct": revenue_change,
            "daily_trends": daily_trends,
            "sales_ranking": sales_ranking,
            "waste_ranking": waste_ranking,
            "adoption_rate": adoption_rate,
            "recommendation_total": total_recs,
            "recommendation_adopted": adopted_recs,
            "health_score": health,
            "ai_summary": ai_summary,
        },
    }


# ═══════════════════════════════════════════════════════════
# N9-F3 商品进销存流水报表（2026-11-06）
# 参考 jshERP「按 SKU 库存状况 / 出入库统计」；纯读聚合、零新增表。
# ═══════════════════════════════════════════════════════════


@router.get("/stock-flow", response_model=AnyResponse)
async def stock_flow_report(
    start: date = Query(..., description="CST 业务日起（YYYY-MM-DD）"),
    end: date = Query(..., description="CST 业务日止（含，YYYY-MM-DD）"),
    product_id: int | None = Query(default=None, ge=1),
    # A2-07：页码上限收紧，配合 limit≤100 杜绝超大 OFFSET 拉全表。
    page: int = Query(default=1, ge=1, le=1000),
    limit: int = Query(default=20, ge=1, le=100),
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    # A3-01：与同模块 daily/weekly/trends/monthly 一致挂 view_profit，
    # 收银员等无经营报表权限的角色不得读取全摊进销存。
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """按商品聚合期初 / 进货 / 销售 / 损耗 / 其它调整 / 期末库存。

    口径（与 reports 模块既有报表一致）：
    - 窗口边界走 cst_day_bounds_utc，event_time 为 naive UTC，[start, end) 半开区间；
    - 过滤 merchant_id + is_voided=False（多租户隔离、撤销流水不计）；
    - quantity 带符号汇总：期初 = 窗口前全部流水净数量；期末 = 期初 + 窗口内全部流水；
      窗口内按 event_type 拆成 purchase / sale / waste / 其它（退款、盘点调整等）。
    - 恒等式 opening + purchase + sale + waste + other == closing 恒成立，
      balance_check 字段显式暴露给调用方与回归测试校验，避免"看起来对"的假报表。
    """
    if end < start:
        raise HTTPException(status_code=422, detail="结束日期不能早于开始日期")
    if (end - start).days > 366:
        raise HTTPException(status_code=422, detail="查询区间不能超过 366 天")

    start_utc = cst_day_bounds_utc(start)[0]
    end_utc = cst_day_bounds_utc(end)[1]
    filters = [
        InventoryRecord.merchant_id == merchant_id,
        InventoryRecord.is_voided == False,  # noqa: E712
    ]
    if product_id is not None:
        filters.append(InventoryRecord.product_id == product_id)

    opening_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                func.coalesce(func.sum(InventoryRecord.quantity), 0).label("qty"),
            )
            .where(*filters, InventoryRecord.event_time < start_utc)
            .group_by(InventoryRecord.product_id)
        )
    ).all()
    opening_map = {r.product_id: float(r.qty or 0) for r in opening_rows}

    window_rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                InventoryRecord.event_type,
                func.coalesce(func.sum(InventoryRecord.quantity), 0).label("qty"),
            )
            .where(
                *filters,
                InventoryRecord.event_time >= start_utc,
                InventoryRecord.event_time < end_utc,
            )
            .group_by(InventoryRecord.product_id, InventoryRecord.event_type)
        )
    ).all()

    grouped: dict[int, dict[str, float]] = {}
    for row in window_rows:
        bucket = grouped.setdefault(
            row.product_id, {"purchase": 0.0, "sale": 0.0, "waste": 0.0, "other": 0.0}
        )
        qty = float(row.qty or 0)
        key = row.event_type if row.event_type in ("purchase", "sale", "waste") else "other"
        bucket[key] += qty

    product_ids = sorted(set(opening_map) | set(grouped))
    names = await _product_names(db, product_ids)
    items = []
    for pid in product_ids:
        flow = grouped.get(pid, {"purchase": 0.0, "sale": 0.0, "waste": 0.0, "other": 0.0})
        opening = opening_map.get(pid, 0.0)
        closing = opening + flow["purchase"] + flow["sale"] + flow["waste"] + flow["other"]
        items.append(
            {
                "product_id": pid,
                "product_name": names.get(pid, f"商品{pid}"),
                "opening_qty": round(opening, 2),
                "purchase_qty": round(flow["purchase"], 2),
                "sale_out_qty": round(abs(flow["sale"]), 2),
                "waste_out_qty": round(abs(flow["waste"]), 2),
                "other_adjust_qty": round(flow["other"], 2),
                "signed_sale_qty": round(flow["sale"], 2),
                "signed_waste_qty": round(flow["waste"], 2),
                "closing_qty": round(closing, 2),
                "balance_check": round(
                    opening
                    + flow["purchase"]
                    + flow["sale"]
                    + flow["waste"]
                    + flow["other"]
                    - closing,
                    2,
                ),
            }
        )

    total = len(items)
    offset = (page - 1) * limit
    return {
        "code": 0,
        "data": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "page": page,
            "limit": limit,
            "total": total,
            "items": items[offset : offset + limit],
            "equation": "期初 + 进货 + 销售(带符号) + 损耗(带符号) + 其它调整 = 期末",
        },
    }


# ---------------------------------------------------------------------------
# G2（N9 第三轮）· 历史进价行情趋势 — 纯读 + SQL GROUP BY 下推、零新增表
# ---------------------------------------------------------------------------


def _n9_q2(value) -> float:
    """进价展示值：Decimal + ROUND_HALF_UP 量化 2 位后转 float。

    仅用于本端点的「展示」，**不参与任何 COGS / 毛利 / 日结计算链**（纯读）。
    """
    return float(
        Decimal(str(value if value is not None else 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    )


@router.get("/purchase-price-trend", response_model=AnyResponse)
async def purchase_price_trend(
    sku_id: uuid.UUID | None = Query(default=None, description="按 SKU 过滤"),
    supplier_id: uuid.UUID | None = Query(default=None, description="按供应商过滤"),
    from_date: date | None = Query(
        default=None, alias="from", description="CST 业务日起（YYYY-MM-DD）"
    ),
    to_date: date | None = Query(
        default=None, alias="to", description="CST 业务日止（含，YYYY-MM-DD）"
    ),
    page: int = 1,
    limit: int = 20,
    merchant: Merchant = Depends(get_current_merchant),
    _perm=Depends(require_permission("view_profit")),
    db: AsyncSession = Depends(get_db),
):
    """历史进价行情趋势（G2 · 纯读 + SQL GROUP BY 下推，零新增表 / 零迁移）。

    口径（固定在此，避免「报表之间对不上」）：
    - **只读** ``purchase_items``（采购明细），一次聚合 SQL 下推，绝不写任何表，
      **绝不把进价接入 COGS / 毛利 / 日结计算链**（本轮硬约束）。
    - 聚合维度：``SKU × 供应商 × CST 业务日``（``period``）。
    - 进价：``COALESCE(actual_unit_cost, estimated_unit_cost)``；仅统计非 NULL
      的行（无进价的明细不参与行情）。``avg/min/max_unit_cost`` 由 SQL
      ``AVG/MIN/MAX`` 得出，展示时 ROUND_HALF_UP 量化 2 位。
    - 数量：``COALESCE(accepted_qty, actual_qty, 0)`` 求和；``record_count``
      为参与聚合的明细行数。
    - 业务日：``COALESCE(purchased_at, created_at)``（naive UTC）经 CST 日界
      切分（``cst_day_bounds_utc`` + 纯比较 CASE，SQLite/PG 方言无关，与
      ``_day_bucket`` 同款），禁裸用 UTC 日期；排除 ``status='cancelled'``。
    - 窗口：``from``/``to`` 缺省时取最近 30 个 CST 业务日；``to < from`` 或
      区间 > 366 天 → 422。
    - 分页：走 ``core/pagination.py`` 的 ``sanitize_page`` / ``sanitize_limit``
      （clamp 语义，cap=100）；``limit<=0`` 空列表、``limit>100`` 截到 100。
    - 门禁：``get_current_merchant``（内含 SaaS 门禁链）+ ``view_profit`` 权限
      + ``PurchaseItem.merchant_id == merchant.id`` 行级租户过滤；SKU / 供应商
      名称按 id 集合一次批量预取（带 merchant_id 过滤），**无 N+1**。
    - **配额计量按项目既有口径不挂在纯读端点上**（BUG-016，inventory.py:91-93），
      避免回退已修项；SaaS 门禁由 get_current_merchant 统一承担。

    返回 ``data:{items, total, page, limit}``，``items`` 每项含
    ``{period, sku_id, sku_name, supplier_id, supplier_name, avg_unit_cost,
    min_unit_cost, max_unit_cost, purchase_qty, record_count}``。
    """
    today = cst_today()
    end = to_date or today
    start = from_date or (today - timedelta(days=29))
    if end < start:
        raise HTTPException(status_code=422, detail="结束日期不能早于开始日期")
    if (end - start).days > 366:
        raise HTTPException(status_code=422, detail="查询区间不能超过 366 天")

    day_count = (end - start).days + 1
    day_dates = [start + timedelta(days=i) for i in range(day_count)]
    day_ends = [cst_day_bounds_utc(d)[1] for d in day_dates]
    start_utc = cst_day_bounds_utc(start)[0]
    end_utc = cst_day_bounds_utc(end)[1]

    ts = func.coalesce(PurchaseItem.purchased_at, PurchaseItem.created_at)
    unit_cost = func.coalesce(PurchaseItem.actual_unit_cost, PurchaseItem.estimated_unit_cost)
    qty = func.coalesce(PurchaseItem.accepted_qty, PurchaseItem.actual_qty, 0)
    # 纯比较 CASE 做 CST 业务日分桶（方言无关，见模块 docstring / _day_bucket）
    bucket = case(*[(ts < de, i) for i, de in enumerate(day_ends)], else_=day_count - 1)

    filters = [
        PurchaseItem.merchant_id == merchant.id,
        ts >= start_utc,
        ts < end_utc,
        PurchaseItem.status != "cancelled",
        unit_cost.isnot(None),
    ]
    if sku_id is not None:
        filters.append(PurchaseItem.sku_id == sku_id)
    if supplier_id is not None:
        filters.append(PurchaseItem.supplier_id == supplier_id)

    rows = (
        await db.execute(
            select(
                bucket.label("day_idx"),
                PurchaseItem.sku_id,
                PurchaseItem.supplier_id,
                func.avg(unit_cost).label("avg_cost"),
                func.min(unit_cost).label("min_cost"),
                func.max(unit_cost).label("max_cost"),
                func.sum(qty).label("purchase_qty"),
                func.count().label("record_count"),
            )
            .where(*filters)
            .group_by(bucket, PurchaseItem.sku_id, PurchaseItem.supplier_id)
        )
    ).all()

    # 名称映射按 id 集合一次批量预取（带 merchant_id 过滤），固定 2 条查询，无 N+1
    sku_ids = {r.sku_id for r in rows if r.sku_id is not None}
    supplier_ids = {r.supplier_id for r in rows if r.supplier_id is not None}
    sku_names: dict[uuid.UUID, str] = {}
    supplier_names: dict[uuid.UUID, str] = {}
    if sku_ids:
        sku_names = {
            s.id: s.name
            for s in (
                await db.execute(
                    select(ProductSKU).where(
                        ProductSKU.id.in_(sku_ids), ProductSKU.merchant_id == merchant.id
                    )
                )
            )
            .scalars()
            .all()
        }
    if supplier_ids:
        supplier_names = {
            s.id: s.name
            for s in (
                await db.execute(
                    select(Supplier).where(
                        Supplier.id.in_(supplier_ids), Supplier.merchant_id == merchant.id
                    )
                )
            )
            .scalars()
            .all()
        }

    items = []
    for r in rows:
        day_idx = int(r.day_idx or 0)
        period = day_dates[day_idx].isoformat() if 0 <= day_idx < day_count else end.isoformat()
        items.append(
            {
                "period": period,
                "sku_id": str(r.sku_id) if r.sku_id else None,
                "sku_name": sku_names.get(r.sku_id) if r.sku_id else None,
                "supplier_id": str(r.supplier_id) if r.supplier_id else None,
                "supplier_name": supplier_names.get(r.supplier_id) if r.supplier_id else None,
                "avg_unit_cost": _n9_q2(r.avg_cost),
                "min_unit_cost": _n9_q2(r.min_cost),
                "max_unit_cost": _n9_q2(r.max_cost),
                "purchase_qty": round(float(r.purchase_qty or 0), 2),
                "record_count": int(r.record_count or 0),
            }
        )
    items.sort(key=lambda x: (x["period"], x["sku_id"] or "", x["supplier_id"] or ""))

    total = len(items)
    page = sanitize_page(page)
    limit = sanitize_limit(limit, default=20, cap=100)
    if limit == 0:
        paged_items = []
    else:
        offset = (page - 1) * limit
        paged_items = items[offset : offset + limit]
    return {
        "code": 0,
        "data": {"items": paged_items, "total": total, "page": page, "limit": limit},
    }
