"""Edge 路由的 Pydantic 请求/响应模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import ApiResponse


class EdgeIngestData(BaseModel):
    accepted: bool = True
    merchant_id: str
    # 幂等去重命中 (merchant_id, event_id) 时无检测结果，默认 0
    detection_count: int = 0
    weight_g: float | None = None
    # 客户端显式携带 event_id 时回显（服务端代生成时也为 UUID，始终回显）
    event_id: str | None = None
    duplicate: bool = False


# ── 响应信封类型别名 ──────────────────────────────────────

EdgeIngestResponse = ApiResponse[EdgeIngestData]


class EdgeIngestRequest(BaseModel):
    """边缘上报请求体（X12：/ingest 此前收 dict 裸透传，垃圾 payload 直接 200 落库）。

    约束口径（与 edge_events 列宽对齐，垃圾类型/超长字段 → 422）：
    - event_id/device/device_id ≤ 64（String(64)）；event_type/model_version ≤ 30
      （String(30)）；image_sha256 ≤ 64（SHA-256 hex 定长）。
    - detections 必须为数组（元素不约束——YOLO 输出字符串或对象均合法）；
      weight_g 必须为数值；sequence 必须为整数。
    - merchant_id 保持 str：无效 UUID 仍由路由显式返回 400/403，维持既有契约。
    - extra="forbid"：未知字段直接 422。生产调用方仅 edge/ 客户端（字段集固定：
      event_id/device_id/event_type/timestamp/occurred_at/detections/weight_g/
      image_sha256/model_version），出现未知字段即为脏数据。
    - event_id 可选：/ingest 由服务端代生成；/ingest/device 缺失仍由路由
      返回 400（allow_generated_event_id=False 语义不变）。
    """

    model_config = ConfigDict(extra="forbid")

    event_id: str | None = Field(default=None, max_length=64)
    merchant_id: str | None = Field(default=None, max_length=64)
    device: str | None = Field(default=None, max_length=64)
    device_id: str | None = Field(default=None, max_length=64)
    event_type: str = Field(default="weight", max_length=30)
    timestamp: str | None = Field(default=None, max_length=64)
    occurred_at: str | None = Field(default=None, max_length=64)
    detections: list[Any] = Field(default_factory=list)
    weight_g: float | None = None
    image_sha256: str | None = Field(default=None, max_length=64)
    model_version: str | None = Field(default=None, max_length=30)
    sequence: int | None = None
