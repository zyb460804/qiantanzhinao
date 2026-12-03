"""
Raspberry Pi 5 Edge Controller
Handles local YOLO inference, weighing module, and offline sync.

Runs end-to-end in SIMULATION mode when hardware / backend are absent,
so the pipeline is verifiable on any machine (no Pi required).

Offline behaviour:
  - Every capture cycle writes a record to a local SQLite queue.
  - A connectivity check runs before each sync; if the backend is
    unreachable the record stays queued and is retried next cycle.
  - On recovery, queued records are POSTed to /api/v1/edge/ingest/device
    and marked synced.

Authentication:
  - Uses X-Api-Key / X-Device-Id / X-Timestamp / X-Nonce headers
    for device-level authentication (see backend device_auth.py).
  - Configure api_key and device_id in edge_config.json.

Idempotency:
  - Each record carries a globally unique event_id (UUID7).
  - Backend deduplicates by event_id unique constraint.
"""

import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx

try:
    from vision.camera import CameraCapture
    from vision.inference import YOLOInference
    from weighing.hx711 import HX711Sensor
except ImportError:
    from edge.vision.camera import CameraCapture
    from edge.vision.inference import YOLOInference
    from edge.weighing.hx711 import HX711Sensor


logger = logging.getLogger(__name__)

_DEFAULT_API_BASE_URL = "http://localhost:8000/api/v1"


def _uuid7() -> str:
    """Generate an RFC 9562 UUID v7 (time-ordered) for event_id."""
    if hasattr(uuid, "uuid7"):
        return str(uuid.uuid7())
    ms = time.time_ns() // 1_000_000
    ts_bytes = ms.to_bytes(6, "big")
    rand_bytes = bytearray(os.urandom(10))
    rand_bytes[0] = (rand_bytes[0] & 0x0F) | 0x70
    rand_bytes[2] = (rand_bytes[2] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=ts_bytes + bytes(rand_bytes)))


class EdgeController:
    """Main edge controller for the QianTan Brain hardware."""

    def __init__(
        self,
        api_base_url: str | None = None,
        db_path: str = "edge_data.db",
        config_path: str = "edge_config.json",
    ):
        self.db_path = Path(db_path)
        self.config = self._load_config(config_path)
        api_cfg = self.config.get("api")
        if not isinstance(api_cfg, dict):
            api_cfg = {}

        resolved_base_url = (
            api_base_url
            if api_base_url is not None
            else (
                api_cfg.get("base_url")
                or self.config.get("api_base_url")
                or self.config.get("base_url")
                or _DEFAULT_API_BASE_URL
            )
        )
        self.api_base_url = str(resolved_base_url).rstrip("/")
        self.api_key = str(api_cfg.get("api_key") or self.config.get("api_key") or "")
        self.device_id = str(api_cfg.get("device_id") or self.config.get("device_id") or "")
        self.online = False
        self._camera: CameraCapture | None = None
        self._hx711: HX711Sensor | None = None
        self._model: YOLOInference | None = None
        self._init_db()

    def _load_config(self, config_path: str) -> dict:
        defaults: dict = {
            "merchant_id": "00000000-0000-0000-0000-000000000000",
            "api": {
                "base_url": _DEFAULT_API_BASE_URL,
                "api_key": "",
                "device_id": "",
            },
            "camera": {"camera_id": 0, "width": 640, "height": 480},
            "hx711": {"dout_pin": 5, "pd_sck_pin": 6, "offset": 0.0, "scale": 1.0},
            "sync": {"interval_s": 30, "max_retries": 3},
        }
        p = Path(config_path)
        if not p.exists():
            return defaults

        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取配置文件失败 (%s): %s，使用默认配置", p, exc)
            return defaults

        if not isinstance(loaded, dict):
            logger.warning("配置文件根节点不是对象 (%s)，使用默认配置", p)
            return defaults

        merged: dict = {
            key: dict(val) if isinstance(val, dict) else val
            for key, val in defaults.items()
        }
        for key, val in loaded.items():
            if key in ("api", "camera", "hx711", "sync") and isinstance(val, dict):
                section = dict(merged[key])
                section.update(val)
                merged[key] = section
            else:
                merged[key] = val

        # Preserve top-level base_url fallback if file omitted nested api.base_url
        loaded_api = loaded.get("api")
        has_nested_base_url = isinstance(loaded_api, dict) and bool(loaded_api.get("base_url"))
        if not has_nested_base_url and (loaded.get("api_base_url") or loaded.get("base_url")):
            merged["api"]["base_url"] = loaded.get("api_base_url") or loaded.get("base_url")

        return merged

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    synced INTEGER DEFAULT 0
                )
                """
            )
            # 定期清理超过 30 天的已同步记录，防止本地 SQLite 无限增长
            conn.execute(
                """
                DELETE FROM pending_records
                WHERE synced = 1 AND created_at < datetime('now', '-30 days')
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _auth_headers(self) -> dict:
        """Build device authentication headers from config."""
        if not self.api_key or not self.device_id:
            return {}
        ts = str(int(time.time()))
        return {
            "X-Api-Key": self.api_key,
            "X-Device-Id": self.device_id,
            "X-Timestamp": ts,
            "X-Nonce": _uuid7(),
        }

    def check_connectivity(self) -> bool:
        """Check if backend API is reachable (HTTP health check)."""
        try:
            r = httpx.get(f"{self.api_base_url}/health", timeout=3.0)
            self.online = r.status_code == 200
        except Exception:  # noqa: BLE001
            self.online = False
        return self.online

    def queue_record(self, record: dict):
        """Persist a capture record into the offline queue."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO pending_records (payload, created_at, synced) VALUES (?, ?, 0)",
                (
                    json.dumps(record, ensure_ascii=False),
                    datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def pending_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT COUNT(*) FROM pending_records WHERE synced=0").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def sync_pending_records(self) -> int:
        """Sync locally cached records to cloud backend. Returns #synced."""
        if not self.api_key or not self.device_id:
            return 0
        if not self.check_connectivity():
            return 0

        sync_cfg = self.config.get("sync", {})
        if not isinstance(sync_cfg, dict):
            sync_cfg = {}
        max_retries = max(1, int(sync_cfg.get("max_retries", 3)))
        backoff_base_s = float(sync_cfg.get("backoff_base_s", 1.0))

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT id, payload FROM pending_records WHERE synced=0 ORDER BY id"
            ).fetchall()
            if not rows:
                return 0

            synced = 0
            for rid, payload in rows:
                ok = False
                data = json.loads(payload)
                for attempt in range(max_retries):
                    try:
                        r = httpx.post(
                            f"{self.api_base_url}/edge/ingest/device",
                            json=data,
                            headers=self._auth_headers(),
                            timeout=10.0,
                        )
                        if r.status_code == 200:
                            resp = r.json()
                            if resp.get("data", {}).get("accepted"):
                                ok = True
                                break
                        logger.warning(
                            "[edge] 同步未接受 (attempt=%d/%d, status=%s)",
                            attempt + 1,
                            max_retries,
                            r.status_code,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[edge] 同步请求异常 (attempt=%d/%d): %s",
                            attempt + 1,
                            max_retries,
                            exc,
                        )
                    if attempt < max_retries - 1:
                        time.sleep(backoff_base_s * (2**attempt))

                if ok:
                    conn.execute("UPDATE pending_records SET synced=1 WHERE id=?", (rid,))
                    synced += 1
                else:
                    break  # stop on first failure, retry next cycle
            conn.commit()
            return synced
        finally:
            conn.close()

    def _get_camera(self) -> CameraCapture:
        if self._camera is None:
            cam_cfg = self.config.get("camera", {})
            if not isinstance(cam_cfg, dict):
                cam_cfg = {}
            cam_kwargs = {
                k: cam_cfg[k]
                for k in ("camera_id", "width", "height")
                if k in cam_cfg
            }
            self._camera = CameraCapture(**cam_kwargs)
        return self._camera

    def _get_hx711(self) -> HX711Sensor:
        if self._hx711 is None:
            hx_cfg = self.config.get("hx711", {})
            if not isinstance(hx_cfg, dict):
                hx_cfg = {}
            hx_kwargs = {
                k: hx_cfg[k]
                for k in ("dout_pin", "pd_sck_pin", "offset", "scale", "known_weight_g", "simulate")
                if k in hx_cfg
            }
            self._hx711 = HX711Sensor(**hx_kwargs)
        return self._hx711

    def _get_model(self) -> YOLOInference:
        if self._model is None:
            self._model = YOLOInference()
        return self._model

    def capture_cycle(self) -> dict | None:
        """
        One capture cycle: camera -> YOLO -> weight -> queue -> (sync).

        Returns the record dict, or None if no frame could be captured.
        """
        cam = self._get_camera()
        hx = self._get_hx711()
        model = self._get_model()

        frame = cam.capture()
        if frame is None:
            print("[edge] 无可用摄像头帧，跳过识别")
            return None

        detections = model.predict(frame)
        weight = hx.read_weight_grams()

        record = {
            "event_id": _uuid7(),
            # merchant/tenant ownership is derived from the authenticated device.
            "device": self.device_id or "raspberry-pi-5",
            "event_type": "vision_weight",
            "timestamp": datetime.now(UTC).isoformat(),
            "detections": detections,
            "weight_g": weight,
            "image_sha256": hashlib.sha256(frame).hexdigest(),
            "model_version": model.model_version,
        }
        self.queue_record(record)
        synced = self.sync_pending_records()
        if synced:
            print(f"[edge] 已同步 {synced} 条记录")
        return record

    def cleanup(self):
        """Release camera and HX711 hardware resources."""
        if self._camera is not None:
            try:
                self._camera.release()
            finally:
                self._camera = None
        if self._hx711 is not None:
            try:
                self._hx711.cleanup()
            finally:
                self._hx711 = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup()

    def run(self):
        """Main loop: periodic capture + sync with offline resilience."""
        print("千摊智脑边缘端启动中...")
        sync_cfg = self.config.get("sync", {})
        interval = sync_cfg.get("interval_s", 30) if isinstance(sync_cfg, dict) else 30
        print(f"采集间隔: {interval}s | 离线队列: {self.pending_count()} 条")
        try:
            while True:
                try:
                    self.capture_cycle()
                except Exception as e:  # noqa: BLE001
                    print(f"[edge] 采集周期异常: {e}")
                # periodic sync even if capture failed
                try:
                    self.sync_pending_records()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[edge] 已停止")
        finally:
            self.cleanup()


if __name__ == "__main__":
    EdgeController().run()
