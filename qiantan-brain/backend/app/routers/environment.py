"""Environment data API router — QWeather integration + DB persistence."""

import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_merchant_id
from app.core.timezone import cst_today
from app.database import get_db
from app.models.environment import EnvironmentRecord
from app.schemas.common import AnyResponse
from app.services.weather import get_forecast_env, get_today_env


router = APIRouter(prefix="/api/v1/env", tags=["environment"])


@router.get("/today", response_model=AnyResponse)
async def get_today(
    city: str = Query(default="上海", max_length=20),
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    db: AsyncSession = Depends(get_db),
):
    """Get today's environment data.

    Checks DB first. If not cached, fetches from QWeather API
    (falls back to mock when API key is not configured).

    「今天」按 CST 业务日：日历键必须与天气服务写端（cst_today()）一致，
    否则部署在非 CST 时区的服务器会在 UTC 16-24 点读写到错误的日期。
    """
    today = cst_today()

    # Check DB cache
    query = select(EnvironmentRecord).where(
        EnvironmentRecord.date == today,
        EnvironmentRecord.city == city,
    )
    result = await db.execute(query)
    cached = result.scalar_one_or_none()

    if cached:
        return {
            "code": 0,
            "data": _record_to_dict(cached),
            "source": "cache",
        }

    # Fetch from API (or mock)
    env_data = await get_today_env(city)
    data_source = env_data.pop("source", "unknown")

    # Persist to DB (source field is not a DB column, already removed)
    record = EnvironmentRecord(**env_data)
    db.add(record)
    try:
        await db.commit()
    except IntegrityError:
        # BE-024：并发冷启动写入同 (date, city) 命中唯一约束 → 回滚并回查缓存。
        await db.rollback()
        cached_after = (await db.execute(query)).scalar_one_or_none()
        if cached_after is not None:
            return {
                "code": 0,
                "data": _record_to_dict(cached_after),
                "source": "cache",
            }

    return {
        "code": 0,
        "data": env_data,
        "source": data_source,
    }


@router.get("/forecast", response_model=AnyResponse)
async def get_forecast(
    city: str = Query(default="上海", max_length=20),
    days: int = Query(default=3, ge=1, le=30),
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    db: AsyncSession = Depends(get_db),
):
    """Get N-day weather forecast. Persists to DB for offline use."""
    forecasts = await get_forecast_env(city, days)

    # Persist forecasts to DB (upsert — skip if already exists)
    # Strip 'source' field before passing to EnvironmentRecord
    # A2-02 / A2-05：一次性查出窗口内已存在的 date 集合再批量 add，
    # 消除循环内逐条 SELECT（天气最多 30 次 N+1）与 check-then-act TOCTOU。
    fc_clean_list = [{k: v for k, v in fc.items() if k != "source"} for fc in forecasts]
    dates = [fc["date"] for fc in fc_clean_list]

    def _date_key(value) -> str:
        # 兼容 date 对象与 "YYYY-MM-DD" 字符串两种数据源形态。
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    existing_dates: set[str] = set()
    if dates:
        existing_rows = await db.execute(
            select(EnvironmentRecord.date).where(
                EnvironmentRecord.city == city,
                EnvironmentRecord.date.in_(dates),
            )
        )
        existing_dates = {_date_key(d) for d in existing_rows.scalars().all() if d is not None}

    saved = 0
    for fc_clean in fc_clean_list:
        if _date_key(fc_clean["date"]) in existing_dates:
            continue
        db.add(EnvironmentRecord(**fc_clean))
        saved += 1

    if saved > 0:
        try:
            await db.commit()
        except IntegrityError:
            # 并发冷启动：另一请求已提交同 (date, city)，唯一约束冲突。
            # GET 语义下按「已存在」静默返回，前端重试安全，绝不冒泡成 500。
            await db.rollback()

    # 顶层 "source" 此前被 AnyResponse(code/message/data) 静默过滤，客户端从未
    # 收到过——删除死键避免误导（数据源信息已含在 data 逐条的 "source" 字段）。
    return {
        "code": 0,
        "data": forecasts,
    }


@router.get("/history", response_model=AnyResponse)
async def get_history(
    city: str = Query(default="上海", max_length=20),
    days: int = Query(default=30, ge=1, le=365),
    merchant_id: uuid.UUID = Depends(get_merchant_id),
    db: AsyncSession = Depends(get_db),
):
    """Get recent environment records from DB (CST-day window)."""
    start_date = cst_today() - timedelta(days=days)

    query = (
        select(EnvironmentRecord)
        .where(
            EnvironmentRecord.date >= start_date,
            EnvironmentRecord.city == city,
        )
        .order_by(EnvironmentRecord.date.desc())
    )
    result = await db.execute(query)
    records = result.scalars().all()

    # 顶层 "count" 同样是 AnyResponse 信封外的死键（len(data) 可得），删除。
    return {
        "code": 0,
        "data": [_record_to_dict(r) for r in records],
    }


def _record_to_dict(r: EnvironmentRecord) -> dict:
    # 修复：0 是合法气象值（0°C 气温、0% 降雨概率），truthy 判断会把它们
    # 误报成缺测 None——冬季 0°C 对环境因子引擎是关键输入。
    return {
        "date": r.date.isoformat(),
        "city": r.city,
        "temp_high": float(r.temp_high) if r.temp_high is not None else None,
        "temp_low": float(r.temp_low) if r.temp_low is not None else None,
        "weather_type": r.weather_type,
        "rainfall_prob": float(r.rainfall_prob) if r.rainfall_prob is not None else None,
        "is_holiday": r.is_holiday,
        "holiday_name": r.holiday_name,
        "day_of_week": r.day_of_week,
        "is_weekend": r.is_weekend,
    }


# ── 二十四节气查找表 (近似日期, 以月日为Key) ─────

SOLAR_TERMS = [
    ("0105", "小寒"),
    ("0120", "大寒"),
    ("0203", "立春"),
    ("0218", "雨水"),
    ("0305", "惊蛰"),
    ("0320", "春分"),
    ("0404", "清明"),
    ("0419", "谷雨"),
    ("0505", "立夏"),
    ("0520", "小满"),
    ("0605", "芒种"),
    ("0621", "夏至"),
    ("0706", "小暑"),
    ("0722", "大暑"),
    ("0807", "立秋"),
    ("0822", "处暑"),
    ("0907", "白露"),
    ("0922", "秋分"),
    ("1008", "寒露"),
    ("1023", "霜降"),
    ("1107", "立冬"),
    ("1122", "小雪"),
    ("1206", "大雪"),
    ("1221", "冬至"),
]

SEASONAL_PRODUCTS = {
    "小寒": "羊肉·白萝卜·冬笋",
    "大寒": "羊肉·白菜·冬笋",
    "立春": "春笋·韭菜·荠菜",
    "雨水": "春笋·韭菜·菠菜",
    "惊蛰": "春笋·韭菜·豆芽",
    "春分": "春笋·香椿·韭菜",
    "清明": "荠菜·莴笋·豆芽",
    "谷雨": "荠菜·黄瓜·莴笋",
    "立夏": "黄瓜·番茄·苦瓜",
    "小满": "黄瓜·番茄·苦瓜",
    "芒种": "西瓜·番茄·苦瓜",
    "夏至": "西瓜·番茄·黄瓜",
    "小暑": "西瓜·番茄·黄瓜·毛豆",
    "大暑": "西瓜·番茄·毛豆·苦瓜",
    "立秋": "西瓜·黄瓜·毛豆",
    "处暑": "西瓜·黄瓜·莲藕",
    "白露": "莲藕·梨·冬瓜",
    "秋分": "莲藕·梨·芋头",
    "寒露": "红薯·芋头·萝卜",
    "霜降": "红薯·萝卜·白菜",
    "立冬": "白菜·萝卜·萝卜",
    "小雪": "白菜·萝卜·红薯",
    "大雪": "白菜·萝卜·芋头",
    "冬至": "羊肉·白萝卜·白菜",
}

SEASONAL_ADVICE = {
    "小暑": [
        {
            "label": "备货",
            "icon": "cart",
            "tone": "info",
            "text": "西瓜、番茄进入当令旺销，西瓜备货量上调 30%。",
        },
        {
            "label": "营销",
            "icon": "spark",
            "tone": "hot",
            "text": '"消暑套餐"组合卖：西瓜+黄瓜+毛豆，客单更高。',
        },
        {
            "label": "时段",
            "icon": "leaf",
            "tone": "warn",
            "text": "午后高温，叶菜易蔫，早市多摆、晚市转清货。",
        },
    ],
    "大暑": [
        {
            "label": "备货",
            "icon": "cart",
            "tone": "info",
            "text": "西瓜、番茄持续旺销，冰镇水果日备货翻倍。",
        },
        {
            "label": "营销",
            "icon": "spark",
            "tone": "hot",
            "text": '"大暑消暑日"，推凉拌菜组合，吸引街坊。',
        },
        {
            "label": "时段",
            "icon": "leaf",
            "tone": "warn",
            "text": "午间高温，叶菜类易枯，早7点前上架，11点后减量。",
        },
    ],
}

DEFAULT_ADVICE = [
    {
        "label": "备货",
        "icon": "cart",
        "tone": "info",
        "text": "根据近期销量和天气，合理安排每日进货量。",
    },
    {
        "label": "营销",
        "icon": "spark",
        "tone": "hot",
        "text": "周末客流大时多备水果和叶菜，工作日以根茎类为主。",
    },
    {
        "label": "时段",
        "icon": "leaf",
        "tone": "warn",
        "text": "早市多摆叶菜，午市以根茎类为主，晚市打折清货。",
    },
]


def resolve_solar_term(mmdd: str) -> dict:
    """Resolve current and next solar terms for an MMDD string.

    Dates before the first January term belong to the previous year's winter
    solstice interval, so the lookup intentionally wraps across year-end.
    """
    sorted_terms = sorted(SOLAR_TERMS, key=lambda x: x[0])
    current_idx = len(sorted_terms) - 1
    for i, (term_date, _name) in enumerate(sorted_terms):
        if term_date <= mmdd:
            current_idx = i
        else:
            break

    next_idx = (current_idx + 1) % len(sorted_terms)
    term_start, current_term = sorted_terms[current_idx]
    term_end, next_term = sorted_terms[next_idx]
    return {
        "solar_term": current_term,
        "term_range": (
            term_start[:2] + "/" + term_start[2:] + " – " + term_end[:2] + "/" + term_end[2:]
        ),
        "next_term": next_term,
    }


@router.get("/solar-term", response_model=AnyResponse)
async def get_solar_term():
    """Get the current solar term and seasonal products."""
    term_data = resolve_solar_term(cst_today().strftime("%m%d"))
    current_term = term_data["solar_term"]
    term_data["in_season_products"] = SEASONAL_PRODUCTS.get(current_term, "西瓜·番茄·黄瓜")
    term_data["in_season_product_list"] = [
        name.strip() for name in term_data["in_season_products"].split("·") if name.strip()
    ]
    term_data["advice"] = SEASONAL_ADVICE.get(current_term, DEFAULT_ADVICE)
    return {"code": 0, "data": term_data}


@router.get("/seasonal", response_model=AnyResponse)
async def get_seasonal_advice(
    merchant_id: uuid.UUID = Depends(get_merchant_id),
):
    """Get seasonal business advice for the calendar page.

    Combines solar-term lookup with merchant-specific weather forecast summary.
    """
    today = cst_today()
    mmdd = today.strftime("%m%d")

    # Resolve the current solar term via the shared lookup so early-January dates
    # correctly wrap back to the previous year's 冬至 instead of defaulting to 小暑
    # (a mid-summer term that would surface heat-wave advice in mid-winter).
    current_term = resolve_solar_term(mmdd)["solar_term"]

    products = SEASONAL_PRODUCTS.get(current_term, "西瓜·番茄·黄瓜")
    advice = SEASONAL_ADVICE.get(current_term, DEFAULT_ADVICE)

    return {
        "code": 0,
        "data": {
            "solar_term": current_term,
            "in_season_products": products,
            "advice": advice,
        },
    }


def _has_api_key() -> bool:
    from app.config import settings

    return bool(settings.weather_api_key)
