"""
Business advice generation engine.
Produces the three-line explainable recommendation format.

Now enhanced with safety stock + reorder point calculations from
GitHub-learned formulas (ForecastIQ, FreshStock AI).
"""

import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import (
    cst_date_of_utc_naive,
    cst_day_bounds_utc,
    cst_days_ago_bounds_utc,
    cst_today,
    utc_now,
)
from app.models.ai_action import AIAction
from app.models.catalog import ProductAlias, ProductSKU
from app.models.environment import EnvironmentRecord
from app.models.inventory import InventoryRecord
from app.models.merchant import Merchant
from app.models.product import ProductCategory
from app.models.recommendation import Recommendation
from app.services.behavior import get_merchant_profile, personalize_recommendation
from app.services.env_engine import EnvFactors, estimate_demand
from app.services.forecast import (
    _env_factors_dict,
    get_sales_history_batch,
    predict_demand,
)
from app.services.inventory_optimizer import (
    InventoryOptimizer,
    _estimate_waste_percentage,
)


logger = logging.getLogger(__name__)

# 冷启动阈值：商户非作废流水覆盖的 CST 业务日不足 3 天（含零数据）时，
# 每日建议返回引导内容而非逐商品建议——零数据下每个商品 current_qty=0，
# 会触发全品类「已缺货立即补货」告警风暴（新商户首屏 10 条缺货噪音）。
COLD_START_MIN_DATA_DAYS = 3

# 采样上限：够到上限即视为数据充足（远超冷启动阈值），不必精确数天数，
# 也避免大商户把整张流水表拉进内存。
_COLD_START_SAMPLE_CAP = 500


async def _count_days_with_records(db: AsyncSession, merchant_id: uuid.UUID) -> int:
    """统计商户非作废库存流水覆盖的不同 CST 业务日数（封顶采样）。

    event_time 为 naive UTC，业务日归属经 cst_date_of_utc_naive 换算
    （与全仓 CST 日界口径一致）。
    """
    rows = (
        await db.execute(
            select(InventoryRecord.event_time)
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided == False,  # noqa: E712
            )
            .limit(_COLD_START_SAMPLE_CAP + 1)
        )
    ).scalars()
    days: set = set()
    sampled = 0
    for t in rows:
        sampled += 1
        if t is not None:
            days.add(cst_date_of_utc_naive(t))
    if sampled > _COLD_START_SAMPLE_CAP:
        return _COLD_START_SAMPLE_CAP
    return len(days)


def _cold_start_recommendations(days_with_data: int) -> list[dict]:
    """冷启动引导建议：2-3 条上手引导，复用三行建议卡片结构
    （suggestion/basis/confidence），前端 advisor 页无需改动即可渲染。"""
    return [
        {
            "product_id": -1,
            "product_name": "语音记账",
            "suggestion": "先语音记 3 笔账（卖了多少、进了多少），我就能给你进货建议",
            "basis": [
                {
                    "factor": "数据积累",
                    "value": f"已记账{days_with_data}天/目标{COLD_START_MIN_DATA_DAYS}天",
                    "impact": "+",
                }
            ],
            "risk_warning": None,
            "recommended_qty": 0,
            "confidence": 1.0,
            "forecast": None,
            "is_onboarding": True,
        },
        {
            "product_id": -2,
            "product_name": "商品库",
            "suggestion": "把常卖的商品添加进商品库（建议先加 3-5 个），建议才能对号入座",
            "basis": [{"factor": "商品档案", "value": "添加后按商品出建议", "impact": "+"}],
            "risk_warning": None,
            "recommended_qty": 0,
            "confidence": 1.0,
            "forecast": None,
            "is_onboarding": True,
        },
        {
            "product_id": -3,
            "product_name": "连续记账",
            "suggestion": f"连续记账满{COLD_START_MIN_DATA_DAYS}天，我会按你的销量习惯给每日进货量",
            "basis": [{"factor": "解锁条件", "value": "记账满3天", "impact": "+"}],
            "risk_warning": None,
            "recommended_qty": 0,
            "confidence": 1.0,
            "forecast": None,
            "is_onboarding": True,
        },
    ]


def generate_daily_advice(
    product_name: str,
    current_inventory_qty: float,
    moving_avg_7d: float,
    moving_avg_30d: float,
    max_historical_daily: float,
    env_factors: EnvFactors,
    forecast_result: dict | None = None,
    optimizer: InventoryOptimizer | None = None,
    product_category: str = "default",
) -> dict:
    """
    Generate a three-line explainable business recommendation.

    Enhanced with safety stock + reorder point calculations from
    GitHub-learned inventory optimization formulas.

    Returns dict with suggestion, basis list, and risk warning.
    """
    # Estimate demand with environment factors
    demand = estimate_demand(
        product_name=product_name,
        moving_avg_7d=moving_avg_7d,
        moving_avg_30d=moving_avg_30d,
        max_historical_daily=max_historical_daily,
        env_factors=env_factors,
    )

    predicted_qty = demand["predicted_qty"]
    coefs = demand["coefficients"]

    # --- Online forecast override (Prophet / moving-average from forecast service) ---
    forecast_model = None
    forecast_bounds = None
    if forecast_result is not None:
        fc_qty = forecast_result.get("predicted_qty")
        if fc_qty is not None:
            predicted_qty = fc_qty
            forecast_model = forecast_result.get("model")
            forecast_bounds = {
                "lower": forecast_result.get("lower_bound"),
                "upper": forecast_result.get("upper_bound"),
            }

    # Build basis list
    basis = []

    # ① 7-day average
    basis.append(
        {
            "factor": "近7日平均销量",
            "value": f"{coefs['moving_avg_7d']}斤",
            "impact": "+",
        }
    )

    # ② Weekend
    if coefs["weekend"] > 1.0:
        basis.append(
            {
                "factor": "周末客流",
                "value": f"预计增加{(coefs['weekend'] - 1) * 100:.0f}%",
                "impact": "+",
            }
        )
    elif coefs["weekend"] < 1.0:
        basis.append(
            {
                "factor": "工作日",
                "value": f"较周末减少{(1 - coefs['weekend']) * 100:.0f}%",
                "impact": "-",
            }
        )

    # ③ Temperature
    if coefs["temperature"] != 1.0:
        direction = "+" if coefs["temperature"] > 1.0 else "-"
        basis.append(
            {
                "factor": f"气温影响({env_factors.temp_high}°C)",
                "value": (
                    f"{'增加' if direction == '+' else '减少'}"
                    f"{abs(coefs['temperature'] - 1) * 100:.0f}%"
                ),
                "impact": direction,
            }
        )

    # ④ Rain
    if coefs["rainfall"] < 1.0:
        basis.append(
            {
                "factor": f"降雨概率({env_factors.rainfall_prob}%)",
                "value": f"预计减少{(1 - coefs['rainfall']) * 100:.0f}%",
                "impact": "-",
            }
        )

    # ⑤ Inventory
    days_of_inventory = current_inventory_qty / moving_avg_7d if moving_avg_7d > 0 else 0
    if days_of_inventory < 1:
        basis.append(
            {
                "factor": "当前库存",
                "value": "不足1天销量",
                "impact": "+",
            }
        )
    elif days_of_inventory > 3:
        basis.append(
            {
                "factor": "当前库存",
                "value": f"充足(可销{days_of_inventory:.0f}天)",
                "impact": "-",
            }
        )

    # ⑥ Holiday
    if coefs["holiday"] != 1.0:
        direction = "+" if coefs["holiday"] > 1.0 else "-"
        basis.append(
            {
                "factor": "节假日影响",
                "value": (
                    f"{'增加' if direction == '+' else '减少'}"
                    f"{abs(coefs['holiday'] - 1) * 100:.0f}%"
                ),
                "impact": direction,
            }
        )

    # ── 库存优化：安全库存 + 再订货点 (GitHub-learned) ────────────────
    # 估算需求标准差 (优先用 forecast 结果，否则用历史数据)
    if forecast_result and "demand_std" in forecast_result:
        demand_std = forecast_result["demand_std"]
    else:
        # 用 7 日和 30 日的差异来粗略估算标准差
        demand_std = abs(moving_avg_7d - moving_avg_30d) * 1.5 + moving_avg_7d * 0.2

    # 使用优化器计算安全库存和再订货点
    opt = optimizer or InventoryOptimizer(service_level=0.95, lead_time_days=1)
    safety_stock = opt.calc_safety_stock(demand_std)
    reorder_point = opt.calc_reorder_point(predicted_qty, safety_stock)

    # 结合安全库存的推荐补货量（覆盖 horizon=1 天 + 安全库存缓冲）
    optimized_qty = opt.calc_order_quantity(
        daily_forecast=predicted_qty,
        horizon_days=1,
        safety_stock=safety_stock,
        current_inventory=current_inventory_qty,
    )
    # 与原始简单公式融合：取两者中较大值（保守策略）
    simple_qty = max(0, predicted_qty - current_inventory_qty)
    recommended_qty = round(max(optimized_qty, simple_qty), 1)

    # 库存可支撑天数
    days_of_inventory = current_inventory_qty / max(predicted_qty, 0.01)

    # 预估损耗率
    waste_pct = _estimate_waste_percentage(
        current_inventory=current_inventory_qty,
        daily_forecast=predicted_qty,
        category=product_category,
    )

    # 紧急程度判定
    if current_inventory_qty <= 0:
        urgency = "critical"
    elif days_of_inventory <= 2:
        urgency = "urgent"
    elif days_of_inventory <= 7:
        urgency = "soon"
    else:
        urgency = "ok"

    # Generate suggestion text
    if recommended_qty > 0:
        suggestion = f"建议明日采购{product_name}{recommended_qty}斤"
        if safety_stock > 0:
            suggestion += f" (含{safety_stock:.1f}斤安全库存)"
    else:
        suggestion = f"{product_name}库存充足，明日无需进货"

    # Generate risk warning
    warnings = []
    if env_factors.rainfall_prob and env_factors.rainfall_prob > 50:
        adjusted = round(recommended_qty * 0.7, 1)
        warnings.append(f"若明日降雨概率超过50%，建议减少至{adjusted}斤")
    if env_factors.temp_high and env_factors.temp_high > 35:
        warnings.append(f"高温天气({env_factors.temp_high}°C)，请注意{product_name}保鲜")
    if predicted_qty > max_historical_daily * 1.2:
        warnings.append("预测值偏高，请注意控制风险")
    if waste_pct > 30:
        warnings.append(f"当前库存潜在损耗率约{waste_pct:.0f}%，建议促销出清")
    if urgency == "critical":
        warnings.append("⚠️ 当前已缺货，请立即补货！")
    elif urgency == "urgent":
        warnings.append(f"🔴 库存仅够{days_of_inventory:.0f}天，请尽快补货")

    risk_warning = "；".join(warnings) if warnings else None

    # Confidence — rule-based estimate
    confidence = 0.78  # Base confidence for rule engine
    if forecast_model is not None and forecast_result is not None:
        confidence = forecast_result.get("confidence", confidence)

    return {
        "product_name": product_name,
        "suggestion": suggestion,
        "basis": basis,
        "risk_warning": risk_warning,
        "recommended_qty": recommended_qty,
        "confidence": confidence,
        "predicted_qty": predicted_qty,
        # ── 新增：库存优化字段 ──
        "inventory_optimization": {
            "safety_stock": round(safety_stock, 2),
            "reorder_point": round(reorder_point, 2),
            "demand_std": round(demand_std, 2),
            "days_until_stockout": round(days_of_inventory, 1),
            "waste_percentage": round(waste_pct, 1),
            "urgency": urgency,
        },
        "forecast": {
            "model": forecast_model,
            "lower_bound": forecast_bounds["lower"] if forecast_bounds else None,
            "upper_bound": forecast_bounds["upper"] if forecast_bounds else None,
        }
        if forecast_model
        else None,
    }


async def _resolve_sku_ids(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    products: Sequence[ProductCategory],
) -> dict[int, uuid.UUID | None]:
    """批量解析品类 → 本商户 SKU id（审计 P1-2：替代循环内逐品类 resolve_sku_id）。

    与 sku_service.resolve_sku_id(product_id=...) 语义一致：该函数的
    product_id 分支只是取品类名后再走「标准名精确匹配 → 别名匹配 → None」，
    而品类对象这里已在手。两次查询覆盖全部品类，替代 N×(1-2) 次。
    口径对齐：标准名匹配只看在售 SKU（is_active），别名匹配不限制 SKU 状态。
    """
    sku_by_name: dict[str, ProductSKU] = {}
    for sku in (
        (
            await db.execute(
                select(ProductSKU).where(
                    ProductSKU.merchant_id == merchant_id,
                    ProductSKU.is_active == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .all()
    ):
        sku_by_name.setdefault(sku.name, sku)

    alias_to_sku: dict[str, uuid.UUID] = {}
    for alias, sku_id in (
        await db.execute(
            select(ProductAlias.alias, ProductAlias.sku_id).where(
                ProductAlias.merchant_id == merchant_id,
            )
        )
    ).all():
        alias_to_sku.setdefault(alias, sku_id)

    resolved: dict[int, uuid.UUID | None] = {}
    for product in products:
        name = (product.name or "").strip()
        matched_sku = sku_by_name.get(name) if name else None
        if matched_sku is not None:
            resolved[product.id] = matched_sku.id
        else:
            resolved[product.id] = alias_to_sku.get(name) if name else None
    return resolved


async def _current_qty_by_product(
    db: AsyncSession, merchant_id: uuid.UUID
) -> dict[tuple[int, uuid.UUID | None], Any]:
    """按 (product_id, sku_id) 聚合当前库存（排除已作废流水）。"""
    rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                InventoryRecord.sku_id,
                func.sum(InventoryRecord.quantity),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.is_voided.is_(False),
            )
            .group_by(InventoryRecord.product_id, InventoryRecord.sku_id)
        )
    ).all()
    return {(pid, sku): total or 0 for pid, sku, total in rows}


async def _sale_totals_by_product(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    since_utc,
) -> dict[tuple[int, uuid.UUID | None], Any]:
    """按 (product_id, sku_id) 聚合 since_utc 起的销售绝对量总和（排除已作废流水）。"""
    rows = (
        await db.execute(
            select(
                InventoryRecord.product_id,
                InventoryRecord.sku_id,
                func.sum(func.abs(InventoryRecord.quantity)),
            )
            .where(
                InventoryRecord.merchant_id == merchant_id,
                InventoryRecord.event_type == "sale",
                InventoryRecord.event_time >= since_utc,
                InventoryRecord.is_voided.is_(False),
            )
            .group_by(InventoryRecord.product_id, InventoryRecord.sku_id)
        )
    ).all()
    return {(pid, sku): total or 0 for pid, sku, total in rows}


def _bucket_qty(
    buckets: dict[tuple[int, uuid.UUID | None], Any],
    pid: int,
    sku_id: uuid.UUID | None,
) -> float:
    """取出某品类的桶合计：未绑定 SKU 只取 NULL 桶，已绑定取 NULL + 本 SKU 桶。

    与原查询的 (sku == X) | (sku IS NULL) / sku IS NULL 过滤等价。
    桶内保留 SQL 的 Decimal 合计，合并后再转 float，数值与单条 SUM 一致。
    """
    total = buckets.get((pid, None), 0)
    if sku_id is not None:
        total = total + buckets.get((pid, sku_id), 0)
    return float(total)


async def build_daily_advice(db: AsyncSession, merchant_id: uuid.UUID) -> dict:
    """编排「每日建议」的数据抓取与生成，供路由层薄封装调用。

    把原先写在 router 里的 ~80 行查询与循环搬到这里，
    路由只负责「取依赖 → 调本函数 → 包信封返回」。
    这样单测可直接打本函数、不依赖 HTTP 层。审计 P1-2 修复后，
    逐商品统计（SKU 解析 / 库存 / 7d / 30d / forecast 历史与环境因子）
    已在服务层统一批量聚合，主循环不再发起任何 SQL。
    """
    # EnvironmentRecord.date 是业务日（CST），取业务「今天」而非服务器本地日期
    today = cst_today()

    # 1. 当前环境（按商户配置城市过滤 + limit(1)，避免多城市缓存引发 MultipleResultsFound）
    merchant = await db.get(Merchant, merchant_id)
    merchant_city = (
        (merchant.preferences or {}).get("merchant_city") if merchant else None
    ) or "上海"
    env_row = (
        (
            await db.execute(
                select(EnvironmentRecord)
                .where(
                    EnvironmentRecord.date == today,
                    EnvironmentRecord.city == merchant_city,
                )
                .order_by(EnvironmentRecord.fetched_at.desc(), EnvironmentRecord.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )

    # 注意判空用 is not None：temp_high=0°C（严寒）/ rainfall_prob=0（确无降雨）
    # 是真实值，falsy 判断会把它们错误替换成默认 25/20。
    env_factors = EnvFactors(
        date=today,
        temp_high=float(env_row.temp_high) if env_row and env_row.temp_high is not None else 25,
        temp_low=float(env_row.temp_low) if env_row and env_row.temp_low is not None else 18,
        rainfall_prob=(
            float(env_row.rainfall_prob) if env_row and env_row.rainfall_prob is not None else 20
        ),
        is_holiday=env_row.is_holiday if env_row else False,
        holiday_name=env_row.holiday_name if env_row else None,
        is_weekend=env_row.is_weekend if env_row else (today.weekday() >= 5),
        day_of_week=today.weekday(),
    )

    # ── 冷启动：记录覆盖 < 3 个 CST 业务日（含零数据）时返回引导建议。
    #    零数据下逐商品 current_qty=0 → 全品类「已缺货立即补货」告警风暴，
    #    且会把垃圾 Recommendation/AIAction 落库。引导路径不写库。
    days_with_data = await _count_days_with_records(db, merchant_id)
    if days_with_data < COLD_START_MIN_DATA_DAYS:
        logger.info("advice cold start: merchant=%s days_with_data=%d", merchant_id, days_with_data)
        return {
            "recommendations": _cold_start_recommendations(days_with_data),
            "recommendation_ids": [],
            "generated_at": utc_now().isoformat(),
            "cold_start": True,
            "days_with_data": days_with_data,
            "env_summary": {
                "temp_high": env_factors.temp_high,
                "rainfall_prob": env_factors.rainfall_prob,
                "is_weekend": env_factors.is_weekend,
                "is_holiday": env_factors.is_holiday,
            },
            "message": f"记账满{COLD_START_MIN_DATA_DAYS}天后解锁每日进货建议",
        }

    # 2. 在售商品 —— 限定为该商户有库存流水的商品。
    #    product_categories 是全局品类字典（跨商户共享），只按 is_active 过滤会把
    #    其他商户的商品也纳入（实测 128 品类 → 单摊 128 条建议撑爆参谋页）。
    #    商户维度锚点：inventory_records.product_id（ORM 参数化查询）。
    active_products = (
        (await db.execute(select(ProductCategory).where(ProductCategory.is_active))).scalars().all()
    )
    merchant_product_ids = set(
        (
            await db.execute(
                select(InventoryRecord.product_id).where(
                    InventoryRecord.merchant_id == merchant_id,
                    InventoryRecord.is_voided.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    products = [p for p in active_products if p.id in merchant_product_ids]

    if not products:
        return {"recommendations": [], "message": "暂无商品品类数据"}

    # 3. 商户行为画像（个性化）
    profile = await get_merchant_profile(db, merchant_id)

    # 4. 创建库存优化器 (一次创建，所有商品复用)
    optimizer = InventoryOptimizer(service_level=0.95, lead_time_days=1)

    # ── 当日幂等：GET /advice/daily 是有副作用的接口（落库 Recommendation +
    #    pending AIAction），叠加 app.js 对 GET 的自动重试（最多 2 次）会成倍
    #    重复写库。这里按 (merchant_id, product_id, CST 当天) 去重：已存在则更新，
    #    不再新建；当日已有 pending 采购动作的 recommendation 不再重复生成。
    today_start_dt = cst_day_bounds_utc(today)[0]
    existing_today_recs: dict[int, Recommendation] = {
        r.product_id: r
        for r in (
            await db.execute(
                select(Recommendation).where(
                    Recommendation.merchant_id == merchant_id,
                    Recommendation.created_at >= today_start_dt,
                )
            )
        )
        .scalars()
        .all()
    }
    existing_pending_rec_ids: set[uuid.UUID] = {
        a.recommendation_id
        for a in (
            await db.execute(
                select(AIAction).where(
                    AIAction.merchant_id == merchant_id,
                    AIAction.action_type == "purchase",
                    AIAction.status == "pending",
                    AIAction.created_at >= today_start_dt,
                )
            )
        )
        .scalars()
        .all()
        if a.recommendation_id is not None
    }

    # 5. 逐商品计算库存 / 销量 / 建议
    # ── 批量预取（审计 P1-2 查询风暴）：SKU 解析、当前库存、7/30 日销量、
    #    forecast 历史与环境因子全部提到循环外，各用一条聚合查询拉回后在内存
    #    分发。过滤口径与原逐商品查询严格一致（同字段、同窗口、同 sku 归并），
    #    返回数值不变；SQL 条数从 ~5-6×品类数 降到固定 ~7 条。
    sku_ids = await _resolve_sku_ids(db, merchant_id, products)

    qty_buckets = await _current_qty_by_product(db, merchant_id)
    seven_days_ago = cst_days_ago_bounds_utc(7)[0]
    sales_7d_buckets = await _sale_totals_by_product(db, merchant_id, seven_days_ago)
    thirty_days_ago = cst_days_ago_bounds_utc(30)[0]
    sales_30d_buckets = await _sale_totals_by_product(db, merchant_id, thirty_days_ago)

    history_targets = [(p.id, sku_ids[p.id]) for p in products]
    sales_histories = await get_sales_history_batch(db, merchant_id, history_targets, days=90)
    # 环境因子复用顶部已查的当天 EnvironmentRecord 行（审计 P1-2：原先每个商品的
    # predict_demand 内部都重查一次）。映射口径与 forecast._get_env_factors 一致。
    env_for_forecast = _env_factors_dict(env_row, today)

    recommendations: list[dict] = []
    saved_rec_ids: list[Recommendation] = []
    # 待生成的 AIAction 规格列表（第一阶段先创建 Recommendation 并 flush 拿到 id，
    # 第二阶段才能把 recommendation_id 正确关联到 AIAction，否则新建的 rec.id 还是 None）
    pending_action_specs: list[dict] = []
    for product in products:
        pid = product.id
        # 解析本商户主 SKU（category:sku 当前一对一，已批量预取）
        sku_id = sku_ids[pid]

        # 当前库存：全部数量变动求和
        current_qty = _bucket_qty(qty_buckets, pid, sku_id)

        # 7 日 / 30 日销量均值（CST 业务日窗口，event_time 为 naive UTC）
        total_sales_7d = _bucket_qty(sales_7d_buckets, pid, sku_id)
        moving_avg_7d = round(total_sales_7d / 7, 1)

        total_sales_30d = _bucket_qty(sales_30d_buckets, pid, sku_id)
        moving_avg_30d = round(total_sales_30d / 30, 1)

        max_daily = max(moving_avg_7d * 1.5, moving_avg_30d * 1.5, 10)

        # 在线预测（Prophet，失败自动回退规则引擎）；env / history 已批量预取注入，
        # 不再逐商品触发环境查询（同一天的环境原先被查 N 次）与历史查询
        try:
            forecast_result = await predict_demand(
                db,
                merchant_id,
                pid,
                sku_id=sku_id,
                env=env_for_forecast,
                history=sales_histories.get((pid, sku_id)),
            )
        except Exception as fe:
            logger.warning("forecast.predict_demand failed, using rule engine: %s", fe)
            forecast_result = None

        advice = generate_daily_advice(
            product_name=product.name,
            current_inventory_qty=current_qty,
            moving_avg_7d=moving_avg_7d,
            moving_avg_30d=moving_avg_30d,
            max_historical_daily=max_daily,
            env_factors=env_factors,
            forecast_result=forecast_result,
            optimizer=optimizer,
            product_category=product.category_group or "default",
        )
        advice["product_id"] = pid
        advice["sku_id"] = str(sku_id) if sku_id else None
        # 占位：flush 后回填，供前端反馈按钮精确定位（避免排序后下标错位）
        advice["recommendation_id"] = None

        # 基于行为画像个性化
        raw_qty = advice.get("recommended_qty", 0)
        personalized_qty = personalize_recommendation(raw_qty, profile)
        advice["recommended_qty"] = personalized_qty
        advice["personalized"] = profile["purchase_style"] != "balanced"

        # 落库 Recommendation 以追踪行为反馈；当日已存在则更新复用，避免每次访问
        # GET /advice/daily 都新建一条（onShow + GET 自动重试会成倍累积）
        existing_rec = existing_today_recs.get(pid)
        if existing_rec:
            existing_rec.suggestion = advice["suggestion"]
            existing_rec.basis = advice.get("basis", [])
            existing_rec.risk_warning = advice.get("risk_warning")
            existing_rec.recommended_qty = Decimal(str(personalized_qty))
            existing_rec.confidence = advice.get("confidence", 0.78)
            if sku_id and not existing_rec.sku_id:
                existing_rec.sku_id = sku_id
            rec = existing_rec
        else:
            rec = Recommendation(
                merchant_id=merchant_id,
                product_id=pid,
                sku_id=sku_id,
                suggestion=advice["suggestion"],
                basis=advice.get("basis", []),
                risk_warning=advice.get("risk_warning"),
                recommended_qty=Decimal(str(personalized_qty)),
                confidence=advice.get("confidence", 0.78),
            )
            db.add(rec)
        saved_rec_ids.append(rec)
        recommendations.append(advice)

        # 仅当有采购建议且当日尚无该建议的 pending 动作时生成（去重，避免重复卡片）。
        # 这里只记录规格，真正建 AIAction 放到第二阶段（flush 拿到 rec.id 之后）。
        if personalized_qty > 0 and rec.id not in existing_pending_rec_ids:
            # 用商品默认采购价估算成本（避免采购卡片永远显示¥0）
            unit_cost = float(product.default_price) if product.default_price else 0
            line_cost = round(unit_cost * float(personalized_qty), 2)
            pending_action_specs.append(
                {
                    "rec": rec,
                    "product_name": product.name,
                    "product_id": pid,
                    "sku_id": sku_id,
                    "qty": float(personalized_qty),
                    "unit_cost": unit_cost,
                    "line_cost": line_cost,
                }
            )

    await db.flush()  # Flush 以拿到所有（新建的）recommendation IDs
    # 第二阶段：基于已 flush 的 rec.id 生成 AIAction
    for spec in pending_action_specs:
        action = AIAction(
            merchant_id=merchant_id,
            recommendation_id=spec["rec"].id,
            action_type="purchase",
            title=f"采购{spec['product_name']}{spec['qty']}斤",
            payload={
                "items": [
                    {
                        "product_id": spec["product_id"],
                        "sku_id": str(spec["sku_id"]) if spec["sku_id"] else None,
                        "qty": spec["qty"],
                        "unit": "斤",
                        "cost": spec["unit_cost"],
                    }
                ],
                "total_cost": spec["line_cost"],
            },
        )
        db.add(action)

    # 回填每条 advice 的 recommendation_id（供前端反馈按钮精确定位）
    # recommendations 与 saved_rec_ids 在同一循环内同步 append，长度严格相等
    for advice, rec in zip(recommendations, saved_rec_ids, strict=True):
        advice["recommendation_id"] = str(rec.id)
    await db.commit()  # 保持 ID 有效，供后续行为反馈

    # 按置信度（最紧急优先）排序
    recommendations.sort(key=lambda x: x.get("recommended_qty", 0), reverse=True)

    return {
        "recommendations": recommendations,
        "recommendation_ids": [str(r.id) for r in saved_rec_ids],
        "generated_at": utc_now().isoformat(),
        "behavior_profile": profile,
        "env_summary": {
            "temp_high": env_factors.temp_high,
            "rainfall_prob": env_factors.rainfall_prob,
            "is_weekend": env_factors.is_weekend,
            "is_holiday": env_factors.is_holiday,
        },
    }
