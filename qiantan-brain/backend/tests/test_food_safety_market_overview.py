"""市场监管大屏聚合只出真实数据 —— 无数据时留空，不回退演示序列。

背景：build_market_overview_data 曾在无真实批次的日期回退一组演示数据
（合格率 98.7%~100%、虚构的品类抽检量与产地分布），summary 另有两项写死指标
（酶抑制率极优占比 94.8、闭环处置率 100.0）。大屏面向市场管理方，这些数字会被
当作全市场快检态势展示，属虚假合规统计。
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_day_bounds_utc, cst_today
from app.models.batch import BatchLifecycle
from app.routers.food_safety import build_market_overview_data


MERCHANT_ID = uuid.UUID(TEST_MERCHANT_ID)


def _batch(purchase_date, **overrides) -> BatchLifecycle:
    fields: dict = {
        "merchant_id": MERCHANT_ID,
        "product_id": 1,
        "batch_label": "B-TEST",
        "purchase_date": purchase_date,
        "purchase_qty": Decimal("10"),
        "remaining_qty": Decimal("10"),
        "status": "sellable",
    }
    fields.update(overrides)
    return BatchLifecycle(**fields)


async def test_empty_database_returns_no_fabricated_numbers(db_session):
    async with db_session() as session:
        data = await build_market_overview_data(session, 14)

    summary = data["summary"]
    assert summary["total_inspections"] == 0
    assert summary["overall_pass_rate"] is None
    assert summary["excellent_inhibition_rate"] is None
    assert summary["closed_loop_disposal_rate"] is None
    assert data["category_breakdown"] == []
    assert data["origin_distribution"] == []
    assert data["recent_alerts"] == []
    assert len(data["trend_14d"]) == 14
    # 每一天都是真实的「0 批次」，而不是演示合格率
    assert all(item["inspected_count"] == 0 for item in data["trend_14d"])
    assert all(item["pass_rate"] is None for item in data["trend_14d"])
    assert all(item["avg_inhibition"] is None for item in data["trend_14d"])


async def test_summary_reflects_real_batches_only(db_session):
    today_start, _ = cst_day_bounds_utc(cst_today())
    async with db_session() as session:
        session.add_all(
            [
                _batch(today_start, inspection_result="pass", origin="山东寿光"),
                _batch(today_start, inspection_result="pass", origin="山东寿光"),
                _batch(today_start, inspection_result="pass", origin="山东寿光"),
                _batch(today_start, inspection_result="pass", origin="山东寿光"),
                _batch(today_start, inspection_result="pass", origin="本地"),
                _batch(today_start, inspection_result="fail", origin="本地", status="locked"),
                _batch(today_start, inspection_result="fail", origin="山东寿光"),
                # 窗口外的旧批次不计入任何指标
                _batch(
                    today_start - timedelta(days=60),
                    inspection_result="fail",
                    origin="窗口外",
                ),
            ]
        )
        await session.commit()
        data = await build_market_overview_data(session, 14)

    summary = data["summary"]
    assert summary["total_inspections"] == 7
    assert summary["overall_pass_rate"] == 71.4
    # 两批不合格中一批已锁定 → 50%，不再是写死的 100%
    assert summary["closed_loop_disposal_rate"] == 50.0
    assert summary["excellent_inhibition_rate"] is None
    assert data["origin_distribution"] == [
        {"name": "山东寿光", "value": 5, "color": "#1b7a44"},
        {"name": "本地", "value": 2, "color": "#d99a26"},
    ]
    today_entry = data["trend_14d"][-1]
    assert today_entry["inspected_count"] == 7
    assert today_entry["pass_count"] == 5
    assert today_entry["fail_count"] == 2
    assert today_entry["pass_rate"] == 71.4
    # 没有批次的日期不编造合格率
    assert data["trend_14d"][-2]["pass_rate"] is None
