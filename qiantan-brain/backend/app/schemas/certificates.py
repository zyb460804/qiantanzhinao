"""供应商证照台账 — 结构化 schema（N9 第三轮 · G1）。

背景：`suppliers.certificates` 历史上是 ``sa.Text`` 自由文本。本模块把它约束为
**受 Pydantic 校验的 JSON 数组**，同时保留「零新增表 / 零迁移」——列仍是 Text，
只把内容升级为 JSON 数组字符串。

字段口径（与 A12a 接口契约一致，不得擅自改名）::

    [{type, no, issued_at, expires_at, note}]

``type ∈ {business_license, production_license, pesticide_report,
animal_quarantine, health_cert, other}``；非法 type / 非法日期 → 422；
``no`` / ``note`` 走 ``sanitize_display_name`` 净化防存储型 XSS。

读时（``parse_certificates``）兼容历史自由文本与结构不全的旧 JSON：
无法解析 / 单条非法一律降级为空数组或跳过，绝不抛 500、绝不伪造证照记录
（与 ``routers/food_safety.py`` 的「诚实口径」一致）。

本模块只做校验 / 序列化 / 解析，**不含任何金额 / COGS / 退款 / 日结逻辑**。
"""

from __future__ import annotations

import json
from datetime import date
from typing import Literal

from pydantic import BaseModel, TypeAdapter, ValidationError

from app.core.sanitize import sanitize_display_name


CertificateType = Literal[
    "business_license",
    "production_license",
    "pesticide_report",
    "animal_quarantine",
    "health_cert",
    "other",
]

#: 对外暴露的合法证照类型，供文档 / 测试共用。
CERTIFICATE_TYPES: tuple[str, ...] = (
    "business_license",
    "production_license",
    "pesticide_report",
    "animal_quarantine",
    "health_cert",
    "other",
)

_NO_MAX_LEN = 100
_NOTE_MAX_LEN = 200


class SupplierCertificate(BaseModel):
    """单张证照。``type`` 必填且受枚举约束；日期为 ``YYYY-MM-DD`` 或 null。"""

    type: CertificateType
    no: str = ""
    issued_at: date | None = None
    expires_at: date | None = None
    note: str | None = None


_CERT_LIST_ADAPTER = TypeAdapter(list[SupplierCertificate])


def _clean_text(raw: str | None, max_len: int) -> str:
    """净化 + 限长：剥脚本/标签字符、零宽字符，NFKC 归一化后截断。"""
    return sanitize_display_name(raw or "")[:max_len]


def validate_and_serialize_certificates(raw) -> str | None:
    """``PUT /catalog/suppliers/{id}`` 的 ``certificates`` 入参校验。

    - ``None`` → 落库 ``None``（清空）；空数组 → ``"[]"``；
    - 非数组（含历史自由文本字符串）→ ``ValueError``（调用方转 422）；
    - 非法 ``type`` / 非法日期 → ``ValueError``（调用方转 422）；
    - 逐项净化 ``no`` / ``note``，再以 JSON 数组字符串返回。

    抛 ``ValueError`` 而非 ``HTTPException``：保持本模块不依赖 Web 层，
    由路由统一转成 422 中文摘要（``main.py`` 的校验处理器同款口径）。
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("证照必须为数组")
    try:
        certs = _CERT_LIST_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        raise ValueError("证照类型或日期格式不正确") from exc
    out = [
        {
            "type": c.type,
            "no": _clean_text(c.no, _NO_MAX_LEN),
            "issued_at": c.issued_at.isoformat() if c.issued_at else None,
            "expires_at": c.expires_at.isoformat() if c.expires_at else None,
            "note": _clean_text(c.note, _NOTE_MAX_LEN) if c.note else None,
        }
        for c in certs
    ]
    return json.dumps(out, ensure_ascii=False)


def parse_certificates(raw) -> list[dict]:
    """读时解析：把 ``sa.Text`` 里的历史内容还原成证照数组，绝不抛 500。

    - ``None`` / 空串 / 非 JSON（历史自由文本，如「营业执照已核验」）→ ``[]``；
    - JSON 但非数组 → ``[]``；
    - 数组中单条非法（未知 type / 坏日期 / 缺字段 / 非对象）→ 跳过该条，
      不影响其余合法条目；
    - 合法条目统一补齐 5 个字段，日期为 ISO 字符串或 ``None``，``no`` / ``note``
      读时再净化一次（防御历史 JSON 里夹带的脚本字符）。
    """
    if not raw or not isinstance(raw, str):
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    result: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            cert = SupplierCertificate.model_validate(item)
        except ValidationError:
            continue
        result.append(
            {
                "type": cert.type,
                "no": _clean_text(cert.no, _NO_MAX_LEN),
                "issued_at": cert.issued_at.isoformat() if cert.issued_at else None,
                "expires_at": cert.expires_at.isoformat() if cert.expires_at else None,
                "note": _clean_text(cert.note, _NOTE_MAX_LEN) if cert.note else None,
            }
        )
    return result
