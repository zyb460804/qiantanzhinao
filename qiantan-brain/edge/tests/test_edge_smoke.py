"""Smoke tests for Edge controller, HX711 scale, camera, API client, and backend contract."""

import io
import json
import logging
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image


EDGE_DIR = Path(__file__).resolve().parents[1]
QB_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = QB_DIR / "backend"

for _p in (str(EDGE_DIR), str(QB_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import edge.main as edge_pkg_main  # noqa: E402
import main as edge_main  # noqa: E402
from vision.api_client import APIClient  # noqa: E402
from vision.camera import CameraCapture  # noqa: E402
from weighing.hx711 import HX711Sensor  # noqa: E402


def _make_jpeg_bytes(color: tuple[int, int, int] = (80, 170, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_dual_import_edge_main_and_subpackages():
    assert hasattr(edge_main, "EdgeController")
    assert hasattr(edge_pkg_main, "EdgeController")
    assert hasattr(edge_main, "_uuid7")
    assert hasattr(edge_pkg_main, "_uuid7")


def test_ed001_loads_nested_api_config_from_example_schema(tmp_path, monkeypatch):
    example_cfg = json.loads(
        (EDGE_DIR / "edge_config.example.json").read_text(encoding="utf-8")
    )
    example_cfg["api"]["base_url"] = "https://edge.example.com/api/v1/"
    example_cfg["api"]["api_key"] = "qt_live_nested_key"
    example_cfg["api"]["device_id"] = "pi5-stall-01"

    cfg_path = tmp_path / "edge_config.json"
    cfg_path.write_text(json.dumps(example_cfg), encoding="utf-8")
    db_path = tmp_path / "edge.db"

    ctrl = edge_main.EdgeController(db_path=str(db_path), config_path=str(cfg_path))
    assert ctrl.api_base_url == "https://edge.example.com/api/v1"
    assert ctrl.api_key == "qt_live_nested_key"
    assert ctrl.device_id == "pi5-stall-01"

    headers = ctrl._auth_headers()
    assert headers["X-Api-Key"] == "qt_live_nested_key"
    assert headers["X-Device-Id"] == "pi5-stall-01"
    assert headers["X-Timestamp"].isdigit()
    assert uuid.UUID(headers["X-Nonce"]).version == 7

    fake_jpeg = _make_jpeg_bytes()

    class _FakeCam:
        def capture(self):
            return fake_jpeg

        def release(self):
            pass

    monkeypatch.setattr(ctrl, "_get_camera", lambda: _FakeCam())
    monkeypatch.setattr(ctrl, "sync_pending_records", lambda: 0)

    record = ctrl.capture_cycle()
    assert record is not None
    assert record["device"] == "pi5-stall-01"


def test_ed001_top_level_fallback_and_explicit_base_url_override(tmp_path):
    flat_cfg = {
        "base_url": "http://legacy-edge:9000/api/v1/",
        "api_key": "qt_flat_key",
        "device_id": "pi5-legacy-02",
    }
    cfg_path = tmp_path / "flat_config.json"
    cfg_path.write_text(json.dumps(flat_cfg), encoding="utf-8")

    ctrl_flat = edge_main.EdgeController(
        db_path=str(tmp_path / "flat.db"),
        config_path=str(cfg_path),
    )
    assert ctrl_flat.api_base_url == "http://legacy-edge:9000/api/v1"
    assert ctrl_flat.api_key == "qt_flat_key"
    assert ctrl_flat.device_id == "pi5-legacy-02"

    ctrl_override = edge_main.EdgeController(
        api_base_url="http://explicit-override:8080/api/v1/",
        db_path=str(tmp_path / "override.db"),
        config_path=str(cfg_path),
    )
    assert ctrl_override.api_base_url == "http://explicit-override:8080/api/v1"


def test_ed002_sync_skips_sqlite_when_credentials_missing(tmp_path, monkeypatch):
    db_path = tmp_path / "edge.db"
    cfg_path = tmp_path / "missing_creds.json"
    cfg_path.write_text(json.dumps({"api": {"api_key": "", "device_id": ""}}), encoding="utf-8")

    ctrl = edge_main.EdgeController(db_path=str(db_path), config_path=str(cfg_path))
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})

    connect_calls = 0
    real_connect = sqlite3.connect

    def _spy_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(edge_main.sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(ctrl, "check_connectivity", lambda: True)

    assert ctrl.sync_pending_records() == 0
    assert connect_calls == 0

    # Ensure no leaked SQLite handles lock the file on Windows
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()


def test_ed002_all_sqlite_connections_closed_on_success_and_error(tmp_path, monkeypatch):
    open_count = 0
    close_count = 0
    real_connect = sqlite3.connect

    class _TrackedConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, *args, **kwargs):
            return self._conn.execute(*args, **kwargs)

        def commit(self):
            return self._conn.commit()

        def close(self):
            nonlocal close_count
            close_count += 1
            return self._conn.close()

    def _tracked_connect(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return _TrackedConn(real_connect(*args, **kwargs))

    monkeypatch.setattr(edge_main.sqlite3, "connect", _tracked_connect)

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"api": {"api_key": "k", "device_id": "d"}}),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(
        db_path=str(tmp_path / "tracked.db"),
        config_path=str(cfg_path),
    )
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})
    assert ctrl.pending_count() == 1

    monkeypatch.setattr(ctrl, "check_connectivity", lambda: True)
    monkeypatch.setattr(
        edge_main.httpx,
        "post",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(edge_main.time, "sleep", lambda _s: None)

    assert ctrl.sync_pending_records() == 0
    assert open_count >= 4
    assert open_count == close_count


def test_ed003_sync_retries_with_exponential_backoff_on_exception(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "api": {"base_url": "http://localhost:8000/api/v1", "api_key": "k", "device_id": "d"},
                "sync": {"max_retries": 3, "backoff_base_s": 1.0},
            }
        ),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(db_path=str(tmp_path / "edge.db"), config_path=str(cfg_path))
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})

    monkeypatch.setattr(ctrl, "check_connectivity", lambda: True)

    sleeps: list[float] = []
    monkeypatch.setattr(edge_main.time, "sleep", lambda s: sleeps.append(s))

    nonces: list[str] = []
    attempts = 0

    def _fake_post(url, json=None, headers=None, timeout=None):
        nonlocal attempts
        attempts += 1
        nonces.append(headers["X-Nonce"])
        if attempts < 3:
            raise httpx.TimeoutException("timed out")
        return httpx.Response(200, json={"code": 0, "data": {"accepted": True}})

    monkeypatch.setattr(edge_main.httpx, "post", _fake_post)

    assert ctrl.sync_pending_records() == 1
    assert attempts == 3
    assert sleeps == [1.0, 2.0]
    assert len(set(nonces)) == 3
    assert ctrl.pending_count() == 0


def test_ed003_sync_retries_with_exponential_backoff_on_non_200(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "api": {"api_key": "k", "device_id": "d"},
                "sync": {"max_retries": 3, "backoff_base_s": 1.0},
            }
        ),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(db_path=str(tmp_path / "edge.db"), config_path=str(cfg_path))
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})

    monkeypatch.setattr(ctrl, "check_connectivity", lambda: True)
    sleeps: list[float] = []
    monkeypatch.setattr(edge_main.time, "sleep", lambda s: sleeps.append(s))

    statuses = [503, 502, 200]

    def _fake_post(url, json=None, headers=None, timeout=None):
        code = statuses.pop(0)
        body = {"code": 0, "data": {"accepted": True}} if code == 200 else {"code": 50300}
        return httpx.Response(code, json=body)

    monkeypatch.setattr(edge_main.httpx, "post", _fake_post)

    assert ctrl.sync_pending_records() == 1
    assert sleeps == [1.0, 2.0]
    assert ctrl.pending_count() == 0


def test_ed003_sync_exhausts_retries_without_early_break(tmp_path, monkeypatch):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "api": {"api_key": "k", "device_id": "d"},
                "sync": {"max_retries": 3, "backoff_base_s": 1.0},
            }
        ),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(db_path=str(tmp_path / "edge.db"), config_path=str(cfg_path))
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})

    monkeypatch.setattr(ctrl, "check_connectivity", lambda: True)
    sleeps: list[float] = []
    monkeypatch.setattr(edge_main.time, "sleep", lambda s: sleeps.append(s))

    attempts = 0

    def _always_fail(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(edge_main.httpx, "post", _always_fail)

    assert ctrl.sync_pending_records() == 0
    assert attempts == 3
    assert sleeps == [1.0, 2.0]
    assert ctrl.pending_count() == 1


def test_ed003_capture_cycle_reuses_instances_and_run_cleans_up_finally(tmp_path, monkeypatch):
    cam_inits = 0
    cam_releases = 0
    hx_inits = 0
    hx_cleanups = 0
    yolo_inits = 0
    frames = [_make_jpeg_bytes(), None]

    class _SpyCamera:
        def __init__(self, **kwargs):
            nonlocal cam_inits
            cam_inits += 1

        def capture(self):
            return frames.pop(0) if frames else None

        def release(self):
            nonlocal cam_releases
            cam_releases += 1

    class _SpyHX711:
        def __init__(self, **kwargs):
            nonlocal hx_inits
            hx_inits += 1

        def read_weight_grams(self):
            return 350.0

        def cleanup(self):
            nonlocal hx_cleanups
            hx_cleanups += 1

    class _SpyYOLO:
        model_version = "demo"

        def __init__(self):
            nonlocal yolo_inits
            yolo_inits += 1

        def predict(self, frame):
            return [{"product_id": 0, "name": "白菜", "confidence": 0.9, "bbox": [1.0, 2.0, 3.0, 4.0]}]

    monkeypatch.setattr(edge_main, "CameraCapture", _SpyCamera)
    monkeypatch.setattr(edge_main, "HX711Sensor", _SpyHX711)
    monkeypatch.setattr(edge_main, "YOLOInference", _SpyYOLO)

    ctrl = edge_main.EdgeController(
        db_path=str(tmp_path / "reuse.db"),
        config_path=str(tmp_path / "missing.json"),
    )
    monkeypatch.setattr(ctrl, "sync_pending_records", lambda: 0)

    rec1 = ctrl.capture_cycle()
    rec2 = ctrl.capture_cycle()
    assert rec1 is not None
    assert rec2 is None
    assert cam_inits == 1
    assert hx_inits == 1
    assert yolo_inits == 1
    assert cam_releases == 0

    def _interrupt(_seconds):
        raise KeyboardInterrupt()

    monkeypatch.setattr(edge_main.time, "sleep", _interrupt)
    ctrl.run()
    assert cam_releases == 1
    assert hx_cleanups == 1


def test_ed004_hx711_init_does_not_autocalibrate_empty_pan():
    hx = HX711Sensor(known_weight_g=200.0, simulate=True)
    assert hx.offset == 0.0
    assert hx.scale == 1.0


def test_ed004_hx711_loads_config_offset_scale_and_explicit_calibrate(tmp_path, monkeypatch):
    hx = HX711Sensor(offset=500000.0, scale=420.0, simulate=True)
    assert hx.offset == 500000.0
    assert hx.scale == 420.0
    assert hx.read_weight_grams() < 5.0

    # Zero scale guard
    hx_zero = HX711Sensor(offset=100.0, scale=0.0, simulate=True)
    assert hx_zero.scale == 1.0

    # Deterministic explicit tare + calibrate
    raw_sequence = iter([1000] * 5 + [101_000] * 5 + [101_000] * 5)
    monkeypatch.setattr(hx, "_read_raw", lambda: next(raw_sequence))
    assert hx.tare(times=5) == 1000.0
    assert hx.calibrate(known_weight_grams=200.0, times=5) == pytest.approx(500.0)
    assert hx.read_weight_grams(samples=5) == pytest.approx(200.0)

    # EdgeController passes offset/scale from config
    cfg_path = tmp_path / "hx_cfg.json"
    cfg_path.write_text(
        json.dumps({"hx711": {"dout_pin": 5, "pd_sck_pin": 6, "offset": 500000.0, "scale": 420.0}}),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(db_path=str(tmp_path / "hx.db"), config_path=str(cfg_path))
    ctrl_hx = ctrl._get_hx711()
    assert ctrl_hx.offset == 500000.0
    assert ctrl_hx.scale == 420.0
    ctrl.cleanup()


def test_ed005_utc_sqlite_timestamp_and_30_day_purge(tmp_path):
    db_path = tmp_path / "purge.db"
    ctrl = edge_main.EdgeController(
        db_path=str(db_path),
        config_path=str(tmp_path / "none.json"),
    )
    ctrl.queue_record({"event_id": edge_main._uuid7(), "event_type": "weight"})

    conn = sqlite3.connect(db_path)
    try:
        stored_ts = conn.execute("SELECT created_at FROM pending_records").fetchone()[0]
        assert "T" not in stored_ts
        datetime.strptime(stored_ts, "%Y-%m-%d %H:%M:%S")

        old_ts = (datetime.now(UTC) - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
        fresh_ts = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO pending_records (payload, created_at, synced) VALUES (?, ?, 1)",
            (json.dumps({"event_id": "old"}), old_ts),
        )
        conn.execute(
            "INSERT INTO pending_records (payload, created_at, synced) VALUES (?, ?, 1)",
            (json.dumps({"event_id": "fresh"}), fresh_ts),
        )
        conn.commit()
    finally:
        conn.close()

    ctrl._init_db()

    conn = sqlite3.connect(db_path)
    try:
        synced_payloads = [
            json.loads(row[0])["event_id"]
            for row in conn.execute("SELECT payload FROM pending_records WHERE synced=1").fetchall()
        ]
    finally:
        conn.close()

    assert synced_payloads == ["fresh"]


def test_ed005_uuid7_api_client_raise_for_status_and_camera_release(caplog):
    u = uuid.UUID(edge_main._uuid7())
    assert u.version == 7
    assert u.variant == uuid.RFC_4122

    # APIClient trailing slash strip + raise_for_status
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.headers.get("X-Device-Id") == "fail":
            return httpx.Response(500, json={"code": 50000, "message": "server error"})
        return httpx.Response(200, json={"code": 0, "data": {"accepted": True}})

    transport = httpx.MockTransport(_handler)
    with APIClient("http://example.test/api/v1/", api_key="k", device_id="ok") as client:
        client.client.close()
        client.client = httpx.Client(transport=transport)
        res = client.upload_recognition("m1", b"jpeg", [])
        assert res["data"]["accepted"] is True
        assert seen_urls[-1] == "http://example.test/api/v1/edge/ingest/device"

    with APIClient("http://example.test/api/v1/", api_key="k", device_id="fail") as fail_client:
        fail_client.client.close()
        fail_client.client = httpx.Client(transport=transport)
        with pytest.raises(httpx.HTTPStatusError):
            fail_client.upload_recognition("m1", b"jpeg", [])

    # CameraCapture.release() idempotency & silent __del__
    caplog.set_level(logging.INFO)
    cam = CameraCapture()
    caplog.clear()
    cam.release()
    cam.__del__()
    assert len(caplog.records) == 0


def test_backend_edge_ingest_payload_contract(tmp_path, monkeypatch):
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    from app.schemas.edge import EdgeIngestRequest  # noqa: E402

    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(
        json.dumps({"api": {"api_key": "k", "device_id": "pi5-contract-01"}}),
        encoding="utf-8",
    )
    ctrl = edge_main.EdgeController(db_path=str(tmp_path / "contract.db"), config_path=str(cfg_path))
    fake_jpeg = _make_jpeg_bytes()

    class _FakeCam:
        def capture(self):
            return fake_jpeg

        def release(self):
            pass

    monkeypatch.setattr(ctrl, "_get_camera", lambda: _FakeCam())
    monkeypatch.setattr(ctrl, "sync_pending_records", lambda: 0)

    record = ctrl.capture_cycle()
    assert record is not None

    validated = EdgeIngestRequest.model_validate(record)
    assert validated.device == "pi5-contract-01"
    assert len(validated.event_id) <= 64
    assert len(validated.image_sha256) == 64
    assert len(validated.model_version) <= 30
    datetime.fromisoformat(validated.timestamp.replace("Z", "+00:00"))
