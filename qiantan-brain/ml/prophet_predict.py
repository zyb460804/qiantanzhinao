"""
Prophet time-series forecasting pipeline for QianTan Brain.
Replaces/supplements rule-engine with ML prediction.

Install: pip install prophet pandas numpy
Usage:   python prophet_predict.py --product baicai --days 7 --compare
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd


try:
    from prophet import Prophet
except ImportError:
    Prophet = None  # checked lazily in train_prophet() / main()

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))


def _date_range(start: date, end: date) -> list[date]:
    days = (end - start).days
    return [start + timedelta(days=i) for i in range(days + 1)]


# Chinese holidays config (2025-2028 verified lunar & statutory holidays)
CN_HOLIDAYS: dict[str, list[date]] = {
    "New Year's Day": (
        [date(2025, 1, 1)]
        + _date_range(date(2026, 1, 1), date(2026, 1, 3))
        + _date_range(date(2027, 1, 1), date(2027, 1, 3))
        + _date_range(date(2028, 1, 1), date(2028, 1, 3))
    ),
    "Spring Festival": (
        _date_range(date(2025, 1, 28), date(2025, 2, 4))    # 除夕 01-28, 初一 01-29
        + _date_range(date(2026, 2, 15), date(2026, 2, 23))  # 除夕 02-16, 初一 02-17
        + _date_range(date(2027, 2, 5), date(2027, 2, 13))   # 除夕 02-05, 初一 02-06
        + _date_range(date(2028, 1, 25), date(2028, 2, 1))   # 除夕 01-25, 初一 01-26
    ),
    "Tomb-Sweeping Day": (
        _date_range(date(2025, 4, 4), date(2025, 4, 6))
        + _date_range(date(2026, 4, 4), date(2026, 4, 6))
        + _date_range(date(2027, 4, 3), date(2027, 4, 5))
        + _date_range(date(2028, 4, 2), date(2028, 4, 4))
    ),
    "Labor Day": (
        _date_range(date(2025, 5, 1), date(2025, 5, 5))
        + _date_range(date(2026, 5, 1), date(2026, 5, 5))
        + _date_range(date(2027, 5, 1), date(2027, 5, 5))
        + _date_range(date(2028, 5, 1), date(2028, 5, 5))
    ),
    "Dragon Boat Festival": (
        _date_range(date(2025, 5, 31), date(2025, 6, 2))    # 端午 05-31
        + _date_range(date(2026, 6, 19), date(2026, 6, 21))  # 端午 06-19
        + [date(2027, 6, 9)]                                 # 端午 06-09
        + [date(2028, 5, 28)]                                # 端午 05-28
    ),
    "Mid-Autumn Festival": (
        [date(2025, 10, 6)]                                  # 中秋 10-06
        + _date_range(date(2026, 9, 25), date(2026, 9, 27))  # 中秋 09-25
        + [date(2027, 9, 15)]                                # 中秋 09-15
        + [date(2028, 10, 3)]                                # 中秋 10-03
    ),
    "National Day": (
        _date_range(date(2025, 10, 1), date(2025, 10, 8))
        + _date_range(date(2026, 10, 1), date(2026, 10, 7))
        + _date_range(date(2027, 10, 1), date(2027, 10, 7))
        + _date_range(date(2028, 10, 1), date(2028, 10, 7))
    ),
}


def build_holidays_df(holidays: dict[str, list[date]] | None = None) -> pd.DataFrame | None:
    """Build Prophet-compatible holidays DataFrame."""
    holiday_map = CN_HOLIDAYS if holidays is None else holidays
    rows = []
    for name, dates in holiday_map.items():
        for d in dates:
            rows.append({"holiday": name, "ds": d, "lower_window": -2, "upper_window": 1})
    return pd.DataFrame(rows) if rows else None


def build_prophet_dataframe(records: list[dict]) -> pd.DataFrame:
    """Convert DB records to Prophet format (ds, y, + regressors)."""
    if not records:
        raise ValueError("Empty dataset")
    df = pd.DataFrame(records)
    df["ds"] = pd.to_datetime(df["date"])
    df["y"] = df["quantity"].astype(float)
    return df


def train_prophet(df: pd.DataFrame, use_regressors: bool = True) -> Prophet:
    """Train Prophet model with optional environmental regressors."""
    if Prophet is None:
        raise ImportError("Prophet is not installed. Install: pip install prophet pandas numpy")

    holiday_df = build_holidays_df()

    model = Prophet(
        growth="linear",
        yearly_seasonality=False,
        weekly_seasonality=True,
        daily_seasonality=False,
        seasonality_mode="additive",
        changepoint_prior_scale=0.05,
        interval_width=0.80,
        holidays=holiday_df,
    )

    if use_regressors:
        for col in ["temp_high", "rainfall_prob", "is_weekend"]:
            if col in df.columns:
                model.add_regressor(col)

    model.fit(df)
    return model


def predict(
    model: Prophet, periods: int = 7, future_regressors: dict | None = None
) -> pd.DataFrame:
    """Generate N-day forecast with optional future regressor values."""
    future = model.make_future_dataframe(periods=periods)

    history_df = getattr(model, "history", None)
    if history_df is not None and not history_df.empty and "ds" in history_df.columns:
        last_train_date = pd.Timestamp(history_df["ds"].max()).date()
    elif getattr(model, "history_dates", None) is not None and len(model.history_dates) > 0:
        last_train_date = pd.Timestamp(max(model.history_dates)).date()
    else:
        last_train_date = pd.Timestamp(future["ds"].min()).date()

    # Ensure regressor columns exist in future dataframe
    for col in getattr(model, "extra_regressors", {}):
        if col in future.columns:
            continue

        hist_lookup: dict[date, float | int | bool] = {}
        hist_mean = 0.0
        if history_df is not None and not history_df.empty and col in history_df.columns:
            numeric_series = pd.to_numeric(history_df[col], errors="coerce").dropna()
            if not numeric_series.empty:
                hist_mean = float(numeric_series.mean())
            if "ds" in history_df.columns:
                for ds_val, col_val in zip(history_df["ds"], history_df[col]):
                    if pd.notna(col_val):
                        hist_lookup[pd.Timestamp(ds_val).date()] = col_val

        raw_vals = (
            future_regressors.get(col)
            if isinstance(future_regressors, dict)
            else None
        )
        vals = list(raw_vals) if raw_vals is not None else []

        col_data = []
        for ds_val in future["ds"]:
            d = pd.Timestamp(ds_val).date()
            idx = (d - last_train_date).days
            if idx <= 0:
                if d in hist_lookup:
                    col_data.append(hist_lookup[d])
                elif col == "is_weekend":
                    col_data.append(int(d.weekday() >= 5))
                else:
                    col_data.append(hist_mean)
            else:
                if vals:
                    col_data.append(vals[idx - 1] if idx <= len(vals) else vals[-1])
                elif col == "is_weekend":
                    col_data.append(int(d.weekday() >= 5))
                else:
                    col_data.append(hist_mean)
        future[col] = col_data

    forecast = model.predict(future)
    return forecast


def ensemble_predict(
    prophet_qty: float,
    rule_qty: float,
    data_days: int,
    prophet_lower: float = 0,
    prophet_upper: float = 0,
) -> dict:
    """Blend Prophet and rule-engine predictions by data maturity."""
    w_p = min(0.7, data_days / 120)
    w_r = 1 - w_p
    blended = round(w_p * prophet_qty + w_r * rule_qty, 1)

    return {
        "blended_prediction": blended,
        "prophet_prediction": round(prophet_qty, 1),
        "rule_engine_prediction": round(rule_qty, 1),
        "prophet_weight": round(w_p, 2),
        "rule_weight": round(w_r, 2),
        "prophet_80ci": [round(prophet_lower, 1), round(prophet_upper, 1)],
        "message": f"ML(w={w_p:.0%}) + rules(w={w_r:.0%}) => {blended} jin",
    }


def _generate_mock_data(product_name: str, days: int = 90) -> list[dict]:
    """Generate mock sales history for demo/testing."""
    np.random.seed(abs(hash(product_name)) % 2**32)
    records = []
    base = abs(hash(product_name)) % 30 + 10  # 10-40 jin/day

    for d in range(days, 0, -1):
        day = date.today() - timedelta(days=d)
        dow = day.weekday()
        is_weekend = dow >= 5
        temp = 20 + np.random.normal(5, 5)

        mult = 1.0
        if is_weekend:
            mult += 0.2
        if temp > 30:
            mult += 0.15
        if np.random.random() < 0.2:
            mult -= 0.1

        qty = max(0, base * mult + np.random.normal(0, base * 0.15))
        records.append(
            {
                "date": day.strftime("%Y-%m-%d"),
                "quantity": round(qty, 1),
                "temp_high": round(temp, 1),
                "rainfall_prob": round(np.random.uniform(0, 80), 1)
                if np.random.random() < 0.25
                else 0,
                "is_weekend": is_weekend,
            }
        )
    return records


def main():
    if Prophet is None:
        print("Install: pip install prophet pandas numpy")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="QianTan Prophet Prediction")
    parser.add_argument("--product", default="baicai")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--data_file", default=None)
    parser.add_argument("--output", default=None)
    parser.add_argument("--compare", action="store_true")
    args = parser.parse_args()

    print("QianTan Brain - Prophet Sales Forecast")
    print(f"  Product: {args.product}")
    print(f"  Horizon: {args.days} days")

    # 1. Load data
    if args.data_file:
        records = pd.read_csv(args.data_file).to_dict("records")
    else:
        print("  [MOCK] No data file provided, using synthetic data")
        records = _generate_mock_data(args.product, 90)

    df = build_prophet_dataframe(records)
    data_days = len(df)
    print(f"  History: {data_days} days")

    # 2. Train
    print("  Training Prophet...")
    model = train_prophet(df)

    # 3. Predict
    forecast = predict(model, periods=args.days)
    future = forecast.tail(args.days)

    results = []
    for _, row in future.iterrows():
        results.append(
            {
                "date": row["ds"].strftime("%Y-%m-%d"),
                "predicted_qty": round(row["yhat"], 1),
                "lower_bound": round(row["yhat_lower"], 1),
                "upper_bound": round(row["yhat_upper"], 1),
            }
        )

    print("\n  Forecast:")
    for r in results:
        print(f"    {r['date']}: {r['predicted_qty']} jin ({r['lower_bound']}~{r['upper_bound']})")

    # 4. Compare with rule engine
    if args.compare:
        print("\n  [COMPARE] vs Rule Engine:")
        try:
            from app.services.env_engine import EnvFactors, estimate_demand

            rule_pred = estimate_demand(
                product_name=args.product,
                moving_avg_7d=df["y"].tail(7).mean(),
                moving_avg_30d=df["y"].tail(30).mean(),
                max_historical_daily=df["y"].max(),
                env_factors=EnvFactors(
                    date=date.today(),
                    temp_high=28,
                    rainfall_prob=20,
                    is_holiday=False,
                    is_weekend=False,
                    day_of_week=date.today().weekday(),
                ),
            )
            rule_qty = rule_pred["predicted_qty"]

            ensemble = ensemble_predict(
                prophet_qty=results[0]["predicted_qty"],
                rule_qty=rule_qty,
                data_days=data_days,
                prophet_lower=results[0]["lower_bound"],
                prophet_upper=results[0]["upper_bound"],
            )

            print(f"    Prophet:    {results[0]['predicted_qty']} jin")
            print(f"    Rule Engine: {rule_qty} jin")
            print(f"    Ensemble:    {ensemble['blended_prediction']} jin")
            print(f"    {ensemble['message']}")
        except ImportError:
            print("    (Rule engine not available)")

    # 5. Save
    if args.output:
        output = {"product": args.product, "data_days": data_days, "predictions": results}
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)
        print(f"\n  [OK] Saved to: {args.output}")


if __name__ == "__main__":
    main()
