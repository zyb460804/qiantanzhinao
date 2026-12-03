"""设备管理 + 价目屏 API (sections 4.15, 4.16)."""

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import get_current_merchant
from app.core.timezone import utc_now
from app.database import get_db
from app.models.catalog import ProductSKU
from app.models.device import Device, PriceDisplay
from app.models.merchant import Merchant
from app.routers.staff import require_permission  # MOD-12④：设备管理端点权限
from app.schemas.common import AnyResponse
from app.schemas.device import (
    DeviceHeartbeatRequest,
    RegisterDeviceRequest,
    SyncPriceDisplayRequest,
)


router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


# ═══ 设备 ═══


@router.get("", response_model=AnyResponse)
async def list_devices(
    merchant: Merchant = Depends(get_current_merchant), db: AsyncSession = Depends(get_db)
):
    rows = (
        (await db.execute(select(Device).where(Device.merchant_id == merchant.id))).scalars().all()
    )
    return {
        "code": 0,
        "data": [
            {
                "device_id": str(d.id),
                "device_type": d.device_type,
                "device_name": d.device_name,
                "serial_number": d.serial_number,
                "is_active": d.is_active,
                "last_heartbeat": d.last_heartbeat.isoformat() if d.last_heartbeat else None,
                "firmware_version": d.firmware_version,
                "last_error": d.last_error,
            }
            for d in rows
        ],
    }


@router.post("", response_model=AnyResponse)
async def register_device(
    body: RegisterDeviceRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12④：设备管理操作挂 change_price（owner/manager，防收银员越权停用设备）
    _perm=Depends(require_permission("change_price")),
):
    if body.serial_number:
        duplicate = await db.scalar(
            select(Device).where(
                Device.merchant_id == merchant.id,
                Device.serial_number == body.serial_number,
            )
        )
        if duplicate:
            raise BizHTTPException(
                status_code=409,
                biz_code=ErrorCode.STATE_CONFLICT,
                detail="该序列号已注册",
            )

    # B-F01（QA 2026-10-10）：设备名净化（此前 XSS 载荷原样落库并回显于列表）。
    device_name = _sanitize_display_name(body.device_name)
    if not device_name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="设备名称不能为空",
        )

    d = Device(
        merchant_id=merchant.id,
        device_type=body.device_type,
        device_name=device_name,
        serial_number=body.serial_number,
        firmware_version=body.firmware_version,
        config=body.config,
    )
    db.add(d)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="该序列号已注册",
        ) from exc
    await db.refresh(d)
    return {"code": 0, "data": {"device_id": str(d.id), "device_type": d.device_type}}


@router.post("/{device_id}/heartbeat", response_model=AnyResponse)
async def device_heartbeat(
    device_id: uuid.UUID,
    body: DeviceHeartbeatRequest | None = None,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    d = await db.get(Device, device_id)
    if not d or d.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="设备不存在")
    if not d.is_active:
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="设备已停用，不能发送心跳",
        )
    d.last_heartbeat = utc_now()
    if body and body.error is not None:
        d.last_error = body.error
    if body and body.firmware_version:
        d.firmware_version = body.firmware_version
    await db.commit()
    return {"code": 0, "message": "heartbeat received"}


@router.delete("/{device_id}", response_model=AnyResponse)
async def deactivate_device(
    device_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12④：设备管理操作挂 change_price（owner/manager，防收银员越权停用设备）
    _perm=Depends(require_permission("change_price")),
):
    d = await db.get(Device, device_id)
    if not d or d.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="设备不存在")
    d.is_active = False
    await db.commit()
    return {"code": 0, "message": "设备已停用"}


@router.post("/{device_id}/activate", response_model=AnyResponse)
async def activate_device(
    device_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # MOD-12④：设备管理操作挂 change_price（owner/manager，防收银员越权停用设备）
    _perm=Depends(require_permission("change_price")),
):
    """重新启用已停用的设备，保留历史心跳/固件信息。

    与 DELETE /{device_id} 配对，避免误停后只能重新注册、丢失设备历史。
    """
    d = await db.get(Device, device_id)
    if not d or d.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="设备不存在")
    if d.is_active:
        # 幂等：已经是激活态直接返回成功，避免重复调用报错。
        return {"code": 0, "message": "设备已处于启用状态"}
    d.is_active = True
    await db.commit()
    return {"code": 0, "message": "设备已启用"}


# ═══ 价目屏 (section 4.16) ═══


@router.get("/price-display", response_model=AnyResponse)
async def list_price_displays(
    merchant: Merchant = Depends(get_current_merchant), db: AsyncSession = Depends(get_db)
):
    rows = (
        (await db.execute(select(PriceDisplay).where(PriceDisplay.merchant_id == merchant.id)))
        .scalars()
        .all()
    )
    sku_ids = {r.sku_id for r in rows}
    sku_map = {}
    if sku_ids:
        skus = (
            (await db.execute(select(ProductSKU).where(ProductSKU.id.in_(sku_ids)))).scalars().all()
        )
        sku_map = {s.id: s.name for s in skus}
    return {
        "code": 0,
        "data": [
            {
                "display_id": str(r.id),
                "sku_name": sku_map.get(r.sku_id, str(r.sku_id)),
                "current_price": r.current_price,
                "sync_status": r.sync_status,
                "last_synced": r.last_synced.isoformat() if r.last_synced else None,
            }
            for r in rows
        ],
    }


async def sync_skus_price_display(
    db: AsyncSession,
    merchant_id: uuid.UUID,
    sku_ids: list[uuid.UUID],
    source: str = "manual",
) -> int:
    """把指定 SKU 的当前售价批量同步到价目屏（PriceDisplay upsert）。

    从 sync_price_display 路由抽取为可导入服务（定价建议一键改价复用，
    避免复制实现）。原实现逐 SKU 两次查询（db.get(ProductSKU) +
    select(PriceDisplay)）构成 N+1；现改为两次批量 in_ 查询后内存比对，
    行为保持一致：
    - 不属于本商户 / 不存在的 SKU 静默跳过（同原逐条 continue）；
    - 首次同步 insert，再次同步 update 同一行（uq_price_display_per_sku）；
    - 统一写 synced 状态与 last_synced；不 commit，由调用方决定事务边界。
    """
    own_ids = list(dict.fromkeys(sku_ids))  # 去重且保序
    if not own_ids:
        return 0

    sku_map = {
        s.id: s
        for s in (
            await db.execute(
                select(ProductSKU).where(
                    ProductSKU.id.in_(own_ids),
                    ProductSKU.merchant_id == merchant_id,
                )
            )
        ).scalars()
    }

    display_map = {
        d.sku_id: d
        for d in (
            await db.execute(
                select(PriceDisplay).where(
                    PriceDisplay.merchant_id == merchant_id,
                    PriceDisplay.sku_id.in_(own_ids),
                )
            )
        ).scalars()
    }

    synced = 0
    now = utc_now()
    for sid in own_ids:
        sku = sku_map.get(sid)
        if sku is None:
            continue
        display = display_map.get(sid)
        if display is None:
            display = PriceDisplay(merchant_id=merchant_id, sku_id=sid)
            db.add(display)
        display.current_price = (
            sku.default_sale_price if sku.default_sale_price is not None else Decimal("0")
        )
        display.price_source = source
        display.sync_status = "synced"
        display.last_synced = now
        synced += 1
    return synced


@router.post("/price-display/sync", response_model=AnyResponse)
async def sync_price_display(
    body: SyncPriceDisplayRequest,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    # BE-014：同步价目屏价格属改价链路，与设备管理同款挂 change_price 权限。
    _perm=Depends(require_permission("change_price")),
):
    """Sync current prices to customer display. Call after price changes."""
    sku_ids = body.sku_ids
    if not sku_ids:
        skus = (
            (
                await db.execute(
                    select(ProductSKU).where(
                        ProductSKU.merchant_id == merchant.id, ProductSKU.is_active.is_(True)
                    )
                )
            )
            .scalars()
            .all()
        )  # noqa: E712
        sku_ids = [s.id for s in skus]
    synced = await sync_skus_price_display(db, merchant.id, sku_ids, body.source)
    await db.commit()
    return {"code": 0, "message": f"已同步 {synced} 个价格到价目屏"}
