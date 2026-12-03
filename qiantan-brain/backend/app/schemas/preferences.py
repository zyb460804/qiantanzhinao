"""摊位分区（zones / zone_assignments）偏好校验 —— 第三轮 R2 · G4。

分区配置与 SKU 归属全部存 Merchant.preferences JSON，零新增表 / 零 Alembic
迁移。本模块只做纯数据校验（不依赖 FastAPI / DB），非法输入抛 ValueError，
由 auth.py 的 PUT /api/v1/auth/me/preferences 统一转成 422。

形状：
    zones: [{id, name}, ...]
    zone_assignments: {"<sku_id>": "<zone_id>", ...}
其中 <sku_id> 泛指商品标识字符串（前端用库存 / 盘点列表共有的 product_id
字符串），value 必须指向 zones 中已存在的 id。
"""

from __future__ import annotations

import re

from app.core.sanitize import sanitize_display_name


ZONE_ID_MAX_LENGTH = 64
ZONE_NAME_MAX_LENGTH = 20
SKU_KEY_MAX_LENGTH = 128
ZONES_MAX_COUNT = 50
_ZONE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def _clean_zone_id(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("分区 id 必须为字符串")
    zid = raw.strip()
    if not zid:
        raise ValueError("分区 id 不能为空")
    if len(zid) > ZONE_ID_MAX_LENGTH:
        raise ValueError(f"分区 id 长度不能超过 {ZONE_ID_MAX_LENGTH} 个字符")
    if not _ZONE_ID_PATTERN.fullmatch(zid):
        raise ValueError("分区 id 仅允许字母、数字、下划线和连字符")
    return zid


def _clean_zone_name(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("分区名称必须为字符串")
    # 与全站展示文本净化链一致（剥零宽/双向控制字符、NFKC、剥标签字符），
    # 防分区名成为存储型 XSS 载荷。
    name = sanitize_display_name(raw)
    if not name:
        raise ValueError("分区名称不能为空")
    if len(name) > ZONE_NAME_MAX_LENGTH:
        raise ValueError(f"分区名称不能超过 {ZONE_NAME_MAX_LENGTH} 个字")
    return name


def validate_zones(raw: object) -> list[dict[str, str]]:
    """校验 zones 列表并返回净化后的 [{id, name}]；id 必须唯一。"""
    if not isinstance(raw, list):
        raise ValueError("zones 必须为数组")
    if len(raw) > ZONES_MAX_COUNT:
        raise ValueError(f"分区数量不能超过 {ZONES_MAX_COUNT} 个")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("每个分区必须为对象")
        zid = _clean_zone_id(entry.get("id"))
        if zid in seen:
            raise ValueError(f"分区 id 重复：{zid}")
        seen.add(zid)
        result.append({"id": zid, "name": _clean_zone_name(entry.get("name"))})
    return result


def validate_assignments(raw: object, valid_ids: set[str]) -> dict[str, str]:
    """校验 zone_assignments；value 必须指向现存 zone id，悬空引用抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("zone_assignments 必须为对象")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or len(key) > SKU_KEY_MAX_LENGTH:
            raise ValueError("商品标识键非法")
        if not isinstance(value, str) or value not in valid_ids:
            raise ValueError(f"商品 {key} 指派了不存在的分区")
        result[key] = value
    return result


def prune_assignments(raw: object, valid_ids: set[str]) -> dict[str, str]:
    """剔除 value 不在 valid_ids 的悬空指派（一致性自愈，不抛错）。"""
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if (
            isinstance(key, str)
            and key
            and len(key) <= SKU_KEY_MAX_LENGTH
            and isinstance(value, str)
            and value in valid_ids
        )
    }
