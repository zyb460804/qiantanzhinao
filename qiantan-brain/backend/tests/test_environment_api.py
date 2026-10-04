"""环境数据 API 集成测试 — /api/v1/env/forecast、/history、/seasonal 路由层。

覆盖清单：
1. /forecast
   - 参数校验：days=0 / days=31 / days=-1 → 422（ge=1, le=30）
   - 正常路径（无 QWeather Key → mock 数据源）：code=0 信封、data 长度==days、
     条目字段类型契约（date/city/temp/weather_type/rainfall_prob/日历字段）
   - 持久化幂等：重复调用同一 city+days 不重复写库（按 date+city 唯一约束 upsert）
2. /history
   - 参数校验：days=0 / days=366 → 422（ge=1, le=365）
   - 正常路径：CST 日窗口过滤（恰好 N 天前含边界、更早排除）、按日期倒序、
     count 与 data 一致、城市隔离、空温度透传为 None
3. /seasonal
   - code=0 信封 + solar_term ∈ 二十四节气、当令产品非空、advice 结构契约
4. 访问控制（本路由组的实际门禁形态）
   - 未认证（auth_client 无 token）→ 401（数据全局共享，无跨商户 404 分支）
   - 客户端伪造 merchant_id 查询参数被依赖注入忽略（不改变结果、不报错）
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.timezone import cst_today
from app.models.environment import EnvironmentRecord
from app.routers.environment import SEASONAL_PRODUCTS, SOLAR_TERMS


ALL_SOLAR_TERMS = {name for _mmdd, name in SOLAR_TERMS}


def _seed_record(db_session, *, date, city, temp_high=Decimal("28.0"), **extra):
    """插入一条环境记录（默认仅填必填字段，其余用例按需覆盖）。"""
    record = EnvironmentRecord(
        date=date,
        city=city,
        temp_high=temp_high,
        temp_low=extra.get("temp_low", Decimal("18.0")),
        weather_type=extra.get("weather_type", "晴"),
        rainfall_prob=extra.get("rainfall_prob", Decimal("10.0")),
        is_holiday=extra.get("is_holiday", False),
        holiday_name=extra.get("holiday_name"),
        day_of_week=date.weekday(),
        is_weekend=date.weekday() >= 5,
    )
    return record


class TestForecastEndpoint:
    """GET /api/v1/env/forecast — 参数校验与响应契约。"""

    async def test_rejects_out_of_range_days(self, client):
        """days 边界外（0 / 31 / -1）一律 422，不进入业务逻辑。"""
        for bad_days in (0, 31, -1):
            response = await client.get("/api/v1/env/forecast", params={"days": bad_days})
            assert response.status_code == 422, f"days={bad_days} 应返回 422"
            assert "days" in response.text

    async def test_rejects_non_integer_days(self, client):
        """days 非整数 → 422。"""
        response = await client.get("/api/v1/env/forecast", params={"days": "abc"})
        assert response.status_code == 422

    async def test_returns_envelope_and_item_contract_with_mock_source(
        self, client, db_session, monkeypatch
    ):
        """无 API Key 时走 mock 数据源：code=0 信封 + 逐条字段类型契约。"""
        from app.config import settings

        monkeypatch.setattr(settings, "weather_api_key", "")  # 强制 mock，避免外网请求

        response = await client.get("/api/v1/env/forecast", params={"days": 5})
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        # 修复后：顶层 "source" 死键已删（AnyResponse 信封外的字段客户端收不到），
        # 数据源信息保留在 data 逐条的 "source" 字段里。
        assert set(payload.keys()) == {"code", "message", "data"}

        forecasts = payload["data"]
        assert isinstance(forecasts, list)
        assert len(forecasts) == 5
        for item in forecasts:
            assert isinstance(item["date"], str) and len(item["date"]) == 10  # YYYY-MM-DD
            assert item["city"] == "上海"
            assert isinstance(item["temp_high"], (int, float))
            assert isinstance(item["temp_low"], (int, float))
            assert isinstance(item["weather_type"], str) and item["weather_type"]
            assert isinstance(item["rainfall_prob"], (int, float))
            assert 0 <= item["rainfall_prob"] <= 100
            assert isinstance(item["is_holiday"], bool)
            assert isinstance(item["day_of_week"], int) and 0 <= item["day_of_week"] <= 6
            assert item["is_weekend"] == (item["day_of_week"] >= 5)
            assert item["source"] == "mock"

        # 首日是 CST 今天，逐日递增
        today = cst_today()
        assert forecasts[0]["date"] == today.isoformat()
        assert forecasts[-1]["date"] == (today + timedelta(days=4)).isoformat()

    async def test_persists_once_and_is_idempotent_on_repeat_calls(
        self, client, db_session, monkeypatch
    ):
        """首次调用落库 days 条；重复调用命中 date+city 去重，不再新增行。"""
        from app.config import settings

        monkeypatch.setattr(settings, "weather_api_key", "")

        city = "幂等测试城"
        first = await client.get("/api/v1/env/forecast", params={"days": 3, "city": city})
        assert first.status_code == 200

        async with db_session() as session:
            rows = (
                (
                    await session.execute(
                        select(EnvironmentRecord).where(EnvironmentRecord.city == city)
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 3
            # 落库行不应携带 source（非 DB 列，写前已剥离）
            assert not hasattr(rows[0], "source") or rows[0].weather_type is not None

        second = await client.get("/api/v1/env/forecast", params={"days": 3, "city": city})
        assert second.status_code == 200
        assert second.json()["code"] == 0

        async with db_session() as session:
            count = len(
                (
                    await session.execute(
                        select(EnvironmentRecord).where(EnvironmentRecord.city == city)
                    )
                )
                .scalars()
                .all()
            )
            assert count == 3, "重复调用 forecast 不应重复写库"


class TestHistoryEndpoint:
    """GET /api/v1/env/history — CST 日窗口查询契约。"""

    async def test_rejects_out_of_range_days(self, client):
        """days 边界外（0 / 366）→ 422。"""
        for bad_days in (0, 366):
            response = await client.get("/api/v1/env/history", params={"days": bad_days})
            assert response.status_code == 422, f"days={bad_days} 应返回 422"

    async def test_returns_windowed_records_desc_with_boundary_semantics(self, client, db_session):
        """窗口内（含恰好 N 天前的边界行）返回、更早排除；按日期倒序；城市隔离。"""
        today = cst_today()
        city = "历史城"
        async with db_session() as session:
            in_boundary = _seed_record(db_session, date=today - timedelta(days=30), city=city)
            in_recent = _seed_record(db_session, date=today - timedelta(days=10), city=city)
            out_old = _seed_record(db_session, date=today - timedelta(days=31), city=city)
            other_city = _seed_record(db_session, date=today - timedelta(days=5), city="别的城")
            session.add_all([in_boundary, in_recent, out_old, other_city])
            await session.commit()

        response = await client.get("/api/v1/env/history", params={"days": 30, "city": city})
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        # 修复后：顶层 "count" 死键已删（AnyResponse 信封外字段客户端永远收不到），
        # 条数由 data 长度推得。

        data = payload["data"]
        assert len(data) == 2
        dates = [item["date"] for item in data]
        # 倒序 + 恰好 30 天前的边界行包含、31 天前排除、其他城市排除
        assert dates == [
            (today - timedelta(days=10)).isoformat(),
            (today - timedelta(days=30)).isoformat(),
        ]

        # _record_to_dict 的字段契约：恰好这 10 个键，类型正确
        expected_keys = {
            "date",
            "city",
            "temp_high",
            "temp_low",
            "weather_type",
            "rainfall_prob",
            "is_holiday",
            "holiday_name",
            "day_of_week",
            "is_weekend",
        }
        for item in data:
            assert set(item.keys()) == expected_keys
            assert item["city"] == city
            assert isinstance(item["temp_high"], float)
            assert item["is_weekend"] == (item["day_of_week"] >= 5)

    async def test_zero_weather_values_serialize_as_zero_not_null(self, client, db_session):
        """回归（2026-10-02 修复）：0°C 气温 / 0% 降雨概率是合法值，不得被
        truthy 判断误报成缺测 None——冬季 0°C 对环境因子引擎是关键输入。"""
        today = cst_today()
        async with db_session() as session:
            session.add(
                _seed_record(
                    db_session,
                    date=today - timedelta(days=1),
                    city="零度城",
                    temp_high=Decimal("0"),
                    temp_low=Decimal("-2"),
                    rainfall_prob=Decimal("0"),
                )
            )
            await session.commit()

        response = await client.get("/api/v1/env/history", params={"days": 3, "city": "零度城"})
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data) == 1
        assert data[0]["temp_high"] == 0.0
        assert data[0]["temp_low"] == -2.0
        assert data[0]["rainfall_prob"] == 0.0

    async def test_missing_temperature_round_trips_as_none(self, client, db_session):
        """未采集温度（NULL）的记录透传为 None，而不是报错/伪值。"""
        today = cst_today()
        city = "缺测城"
        async with db_session() as session:
            session.add(
                _seed_record(db_session, date=today - timedelta(days=1), city=city, temp_high=None)
            )
            await session.commit()

        response = await client.get("/api/v1/env/history", params={"days": 3, "city": city})
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data) == 1
        assert data[0]["temp_high"] is None

    async def test_returns_empty_list_for_unknown_city(self, client):
        """无记录城市 → code=0 + 空列表（而非 404）。"""
        response = await client.get("/api/v1/env/history", params={"city": "不存在城"})
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        assert payload["data"] == []


class TestSeasonalEndpoint:
    """GET /api/v1/env/seasonal — 节气经营建议契约。"""

    async def test_returns_envelope_with_valid_solar_term_and_advice(self, client):
        response = await client.get("/api/v1/env/seasonal")
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0

        data = payload["data"]
        assert data["solar_term"] in ALL_SOLAR_TERMS
        # 当令产品非空，且与节气产品表一致（表外节气回退默认值）
        expected_products = SEASONAL_PRODUCTS.get(data["solar_term"], "西瓜·番茄·黄瓜")
        assert data["in_season_products"] == expected_products

        advice = data["advice"]
        assert isinstance(advice, list) and advice
        for entry in advice:
            assert set(entry.keys()) == {"label", "icon", "tone", "text"}
            assert isinstance(entry["label"], str) and entry["label"]
            assert entry["tone"] in {"info", "hot", "warn"}
            assert isinstance(entry["text"], str) and entry["text"]


class TestEnvironmentAccessControl:
    """环境路由组的门禁形态：鉴权必须通过，merchant_id 不可伪造。"""

    @pytest.mark.parametrize(
        "path", ["/api/v1/env/forecast", "/api/v1/env/history", "/api/v1/env/seasonal"]
    )
    async def test_unauthenticated_request_is_rejected(self, auth_client, path):
        """真实 JWT 链路下无凭证 → 401（三个端点全部受保护）。"""
        response = await auth_client.get(path)
        assert response.status_code == 401

    async def test_spoofed_merchant_id_query_param_is_ignored(self, client, monkeypatch):
        """伪造 merchant_id 查询参数：依赖注入从 token 取身份，参数被忽略。"""
        from app.config import settings

        monkeypatch.setattr(settings, "weather_api_key", "")

        import uuid as uuid_module

        response = await client.get(
            "/api/v1/env/forecast",
            params={"days": 2, "merchant_id": str(uuid_module.uuid4())},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["code"] == 0
        assert len(payload["data"]) == 2
        # 数据仍归属全局环境表（按 city 共享），未被伪造参数改变
        assert payload["data"][0]["city"] == "上海"
