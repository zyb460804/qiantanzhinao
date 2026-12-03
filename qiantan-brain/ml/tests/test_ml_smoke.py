"""Smoke tests for ML dataset preparation, ONNX manifest, and Prophet forecasting."""

import hashlib
import io
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
import yaml
from PIL import Image


QB_DIR = Path(__file__).resolve().parents[2]
if str(QB_DIR) not in sys.path:
    sys.path.insert(0, str(QB_DIR))

from edge.vision.inference import YOLOInference  # noqa: E402
from ml import (  # noqa: E402
    evaluate_yolo,
    generate_synthetic_dataset,
    prepare_dataset,
    prophet_predict,
    train_yolo,
)


def _save_dummy_image(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (100, 180, 90)).save(buf, format="PNG")
    path.write_bytes(buf.getvalue())


def test_ml001_class_names_canonical_consistency():
    canonical = YOLOInference.CLASSES
    assert len(canonical) == 15
    assert len(set(canonical)) == 15
    assert prepare_dataset.CLASS_NAMES == canonical
    assert generate_synthetic_dataset.CLASSES == canonical
    assert generate_synthetic_dataset.CLASS_NAMES == canonical
    assert evaluate_yolo.CLASS_NAMES == canonical
    assert train_yolo.CLASS_NAMES == canonical
    assert set(prepare_dataset.PINYIN_MAP.keys()) == set(canonical)


def test_ml001_prepare_dataset_layout_and_data_yaml(tmp_path):
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "prepared"

    # Populate both Chinese directory ("菠菜" -> class 1) and Pinyin directory ("doupi" -> class 9)
    for i in range(10):
        img_zh = raw_dir / "菠菜" / f"img_{i:02d}.png"
        _save_dummy_image(img_zh)
        img_zh.with_suffix(".txt").write_text("1 0.5 0.5 0.4 0.4\n", encoding="utf-8")

        img_py = raw_dir / "doupi" / f"img_{i:02d}.png"
        _save_dummy_image(img_py)
        img_py.with_suffix(".txt").write_text("9 0.5 0.5 0.3 0.3\n", encoding="utf-8")

    stats = prepare_dataset.split_dataset(str(raw_dir), str(out_dir))
    assert set(stats.keys()) == {"菠菜", "豆皮"}

    for split in ("train", "val", "test"):
        assert (out_dir / "images" / split).is_dir()
        assert (out_dir / "labels" / split).is_dir()
        assert not (out_dir / split / "images").exists()

    # Verify generate_empty_labels uses images/{split} and labels/{split}
    unlabeled = out_dir / "images" / "val" / "extra_unlabeled.png"
    _save_dummy_image(unlabeled)
    prepare_dataset.generate_empty_labels(str(out_dir))
    empty_lbl = out_dir / "labels" / "val" / "extra_unlabeled.txt"
    assert empty_lbl.exists()
    assert empty_lbl.read_text(encoding="utf-8") == ""

    data_yaml = out_dir / "data.yaml"
    assert data_yaml.exists()
    parsed = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    assert parsed["path"] == out_dir.resolve().as_posix()
    assert parsed["train"] == "images/train"
    assert parsed["val"] == "images/val"
    assert parsed["test"] == "images/test"
    assert parsed["nc"] == 15
    assert [parsed["names"][i] for i in range(15)] == YOLOInference.CLASSES


def test_ml001_generate_synthetic_dataset_and_data_yaml(tmp_path):
    syn_dir = tmp_path / "synthetic"
    generate_synthetic_dataset.generate(syn_dir, per_class=3)

    train_imgs = list((syn_dir / "images" / "train").glob("*.png"))
    val_imgs = list((syn_dir / "images" / "val").glob("*.png"))
    train_lbls = list((syn_dir / "labels" / "train").glob("*.txt"))
    val_lbls = list((syn_dir / "labels" / "val").glob("*.txt"))

    assert len(train_imgs) == 45
    assert len(val_imgs) == 15
    assert len(train_lbls) == 45
    assert len(val_lbls) == 15

    sample_line = train_lbls[0].read_text(encoding="utf-8").strip().split()
    assert len(sample_line) == 5
    assert 0 <= int(sample_line[0]) < 15

    data_yaml = syn_dir / "data.yaml"
    assert data_yaml.exists()
    parsed = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    assert parsed["path"] == syn_dir.resolve().as_posix()
    assert parsed["train"] == "images/train"
    assert parsed["val"] == "images/val"
    assert parsed["nc"] == 15
    assert [parsed["names"][i] for i in range(15)] == YOLOInference.CLASSES


def test_ml001_evaluate_yolo_resolves_val_dir_from_data_yaml(tmp_path):
    ds_dir = tmp_path / "custom_ds"
    val_dir = ds_dir / "custom_images" / "val"
    val_dir.mkdir(parents=True)
    yaml_path = ds_dir / "data.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {"path": ds_dir.as_posix(), "train": "custom_images/train", "val": "custom_images/val"}
        ),
        encoding="utf-8",
    )
    resolved = evaluate_yolo.resolve_val_images_dir(yaml_path)
    assert resolved == val_dir.resolve()


def test_ml002_write_model_manifest_matches_edge_inference(tmp_path, monkeypatch):
    onnx_path = tmp_path / "yolov8n_products.onnx"
    onnx_bytes = b"ONNX-FAKE-MODEL-BINARY-V1"
    onnx_path.write_bytes(onnx_bytes)
    manifest_path = tmp_path / "model-manifest.json"

    manifest = train_yolo.write_model_manifest(
        onnx_path,
        manifest_path,
        input_size=640,
        training_dataset="datasets/products",
    )
    assert manifest["schema_version"] == 1
    assert manifest["model_file"] == "yolov8n_products.onnx"
    assert manifest["sha256"] == hashlib.sha256(onnx_bytes).hexdigest()
    assert manifest["input_size"] == 640
    assert manifest["classes"] == YOLOInference.CLASSES

    monkeypatch.setattr(YOLOInference, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(YOLOInference, "MODEL_PATH", onnx_path)
    monkeypatch.setattr(YOLOInference, "MANIFEST_PATH", manifest_path)

    # Bypass actual onnxruntime session load while still verifying manifest + digest logic
    loaded = YOLOInference.__new__(YOLOInference)
    loaded.manifest = loaded._load_manifest()
    assert loaded.manifest == json.loads(manifest_path.read_text(encoding="utf-8"))
    assert loaded._verify_model_digest() is True

    # Tampered model binary must fail closed
    onnx_path.write_bytes(b"TAMPERED-ONNX-BYTES")
    assert loaded._verify_model_digest() is False


def test_ml003_prophet_imports_cleanly_and_guards_train_without_prophet(monkeypatch):
    monkeypatch.setattr(prophet_predict, "Prophet", None)
    df = prophet_predict.build_prophet_dataframe(
        [{"date": "2026-01-01", "quantity": 10.0}]
    )
    with pytest.raises(ImportError):
        prophet_predict.train_prophet(df)


def test_ml003_cn_holidays_multi_year_lunar_dates():
    holidays = prophet_predict.CN_HOLIDAYS
    expected_groups = {
        "New Year's Day",
        "Spring Festival",
        "Tomb-Sweeping Day",
        "Labor Day",
        "Dragon Boat Festival",
        "Mid-Autumn Festival",
        "National Day",
    }
    assert expected_groups.issubset(set(holidays.keys()))

    sf = set(holidays["Spring Festival"])
    # 2026: 除夕 02-16, 初一 02-17
    assert {date(2026, 2, 16), date(2026, 2, 17)}.issubset(sf)
    # 2027: 除夕 02-05, 初一 02-06 (must NOT contain wrong Jan 26..Feb 1)
    assert {date(2027, 2, 5), date(2027, 2, 6), date(2027, 2, 13)}.issubset(sf)
    assert date(2027, 1, 26) not in sf
    # 2028: 除夕 01-25, 初一 01-26
    assert {date(2028, 1, 25), date(2028, 1, 26)}.issubset(sf)

    # Dragon Boat & Mid-Autumn across 2026-2028
    assert date(2026, 6, 19) in holidays["Dragon Boat Festival"]
    assert date(2027, 6, 9) in holidays["Dragon Boat Festival"]
    assert date(2028, 5, 28) in holidays["Dragon Boat Festival"]

    assert date(2026, 9, 25) in holidays["Mid-Autumn Festival"]
    assert date(2027, 9, 15) in holidays["Mid-Autumn Festival"]
    assert date(2028, 10, 3) in holidays["Mid-Autumn Festival"]

    df_holidays = prophet_predict.build_holidays_df()
    assert df_holidays is not None
    assert {"holiday", "ds", "lower_window", "upper_window"}.issubset(df_holidays.columns)


def test_ml003_predict_regressor_indexing_backtest_and_edge_cases():
    class _StubProphet:
        def __init__(self, history_df: pd.DataFrame, regressors: list[str]):
            self.history = history_df
            self.extra_regressors = {name: {} for name in regressors}
            self.last_future: pd.DataFrame | None = None

        def make_future_dataframe(self, periods: int) -> pd.DataFrame:
            last_ds = pd.Timestamp(self.history["ds"].max())
            all_dates = list(self.history["ds"]) + [
                last_ds + timedelta(days=i) for i in range(1, periods + 1)
            ]
            return pd.DataFrame({"ds": all_dates})

        def predict(self, future: pd.DataFrame) -> pd.DataFrame:
            self.last_future = future.copy()
            out = future[["ds"]].copy()
            out["yhat"] = 20.0
            out["yhat_lower"] = 18.0
            out["yhat_upper"] = 22.0
            return out

    # Backtesting history ends on 2025-06-10 (Tuesday)
    hist = pd.DataFrame(
        [
            {"ds": pd.Timestamp("2025-06-08"), "y": 25.0, "temp_high": 20.0, "is_weekend": 1},
            {"ds": pd.Timestamp("2025-06-09"), "y": 21.0, "temp_high": 22.0, "is_weekend": 0},
            {"ds": pd.Timestamp("2025-06-10"), "y": 22.0, "temp_high": 24.0, "is_weekend": 0},
        ]
    )

    # 1. Exact backtesting future_regressors
    stub1 = _StubProphet(hist, ["temp_high", "is_weekend"])
    prophet_predict.predict(stub1, periods=3, future_regressors={"temp_high": [31.0, 32.0, 33.0]})
    assert stub1.last_future is not None
    assert stub1.last_future["temp_high"].tolist() == [20.0, 22.0, 24.0, 31.0, 32.0, 33.0]

    # 2. Shorter regressor sequence -> forward-fills last provided value (no IndexError, no 0)
    stub2 = _StubProphet(hist, ["temp_high", "is_weekend"])
    prophet_predict.predict(stub2, periods=4, future_regressors={"temp_high": [31.0, 32.0]})
    assert stub2.last_future is not None
    assert stub2.last_future["temp_high"].tail(4).tolist() == [31.0, 32.0, 32.0, 32.0]
    # 2025-06-11 (Wed)=0, 12(Thu)=0, 13(Fri)=0, 14(Sat)=1
    assert stub2.last_future["is_weekend"].tail(4).tolist() == [0, 0, 0, 1]

    # 3. future_regressors=None -> uses historical mean (22.0) and calendar is_weekend
    stub3 = _StubProphet(hist, ["temp_high", "is_weekend"])
    prophet_predict.predict(stub3, periods=4, future_regressors=None)
    assert stub3.last_future is not None
    assert stub3.last_future["temp_high"].tail(4).tolist() == [22.0, 22.0, 22.0, 22.0]
    assert stub3.last_future["is_weekend"].tail(4).tolist() == [0, 0, 0, 1]
