"""通用 API 响应信封 — 所有路由统一使用，替代 response_model=dict。"""

from decimal import Decimal
from typing import Annotated, Any, Generic, TypeVar

from pydantic import BaseModel, Field, PlainSerializer, model_serializer


T = TypeVar("T")

#: Decimal 字段类型——Pydantic v2 默认把 Decimal 序列化为 JSON 字符串，
#: 前端不兼容。用 PlainSerializer 强制输出为 float number，保持前端兼容。
DecimalNum = Annotated[Decimal, PlainSerializer(lambda x: float(x), return_type=float)]


class PaginatedMeta(BaseModel):
    page: int
    limit: int
    total: int | None = None


class ApiResponse(BaseModel, Generic[T]):
    """标准 API 响应信封 — data 强类型，用于响应结构固定的路由。"""

    code: int = 0
    message: str = ""
    data: T | None = None


class AnyResponse(BaseModel):
    """灵活响应信封 — data 可以是任意类型（dict/list/str/None）。

    用于响应结构不固定或渐进迁移中的路由。

    BUG-08：补 meta 可选字段 —— 分页端点（pos/orders、inventory/history、
    inventory/stocktake/history、voice/logs 等）返回 {"code","data","meta"}，
    此前本模型无 meta 且 Pydantic v2 默认 extra=ignore，meta 被静默丢弃，
    客户端拿不到 page/limit 无法正确翻页/感知截断。统一复用 PaginatedMeta
    类型，与 catalog /skus（PaginatedResponse）信封口径一致。

    序列化时 meta=None 会从输出中剔除（wrap serializer），保证未分页路由
    的响应体与历史结构逐字段一致（不多出 "meta": null）。
    """

    code: int = 0
    message: str = ""
    data: Any = None
    meta: PaginatedMeta | None = None

    @model_serializer(mode="wrap")
    def _serialize_omit_none_meta(self, handler):
        out = handler(self)
        if isinstance(out, dict) and self.meta is None:
            out.pop("meta", None)
        return out


class PaginatedResponse(BaseModel, Generic[T]):
    """带分页元数据的响应信封。"""

    code: int = 0
    message: str = ""
    data: list[T] = Field(default_factory=list)
    meta: PaginatedMeta | None = None
