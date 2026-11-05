"""精确业务错误码抽样回归（P1-4 第二批：BizHTTPException 铺码）。

验证目标：
1. 高频错误端点的错误信封 ``{code, message, detail}`` 中 ``code`` 是精确
   段内业务码（40001 缺字段 / 40002 金额 / 40003 数量 / 40901 日结锁定 /
   40902 库存不足 / 40903 状态冲突 / 40301 越权 / 40101 凭证错误）；
2. ``detail`` 文案与铺码前完全一致（兼容铁律：只加 code，不改文案/状态码）；
3. 未铺码的 raise 仍走 ``code_for_status`` 默认映射（404→40400），
   证明铺码是纯加法、不影响既有响应。
"""

import uuid

from fastapi import HTTPException
from tests.conftest import TEST_MERCHANT_ID

from app.core.error_codes import (
    BizHTTPException,
    ErrorCode,
    code_for_status,
    error_envelope,
)
from app.models.voice import VoiceLog


# asyncio_mode=auto：异步用例无需显式标记；同步用例不加 pytestmark，
# 避免「sync 函数带 asyncio mark」的 PytestWarning。


def _assert_envelope(res, status: int, code: int, detail: str | None = None) -> dict:
    """统一断言：状态码 + 信封形状 + code +（可选）detail 原文。"""
    assert res.status_code == status
    body = res.json()
    assert set(body) == {"code", "message", "detail"}, f"信封形状漂移: {body}"
    assert body["code"] == code
    assert body["message"] == body["detail"]  # message 是 detail 的字符串形态
    if detail is not None:
        assert body["detail"] == detail
    return body


# ═══════════════════════════════════════════════════════════════
# 4000x 参数段：缺字段 / 金额 / 数量
# ═══════════════════════════════════════════════════════════════


async def test_voice_parse_text_empty_gets_param_missing(client):
    """voice 空内容 422 → 40001（参数缺字段，422 允许携带 4000x 段内码）。"""
    res = await client.post("/api/v1/voice/parse-text", json={"text": "   "})
    _assert_envelope(res, 422, 40001, "请说出或输入要记的内容")


async def test_voice_confirm_credit_without_customer_gets_param_missing(client, db_session):
    """voice 赊账缺客户名 400 → 40001（detail 与铺码前逐字一致）。"""
    log_id = uuid.uuid4()
    async with db_session() as s:
        s.add(
            VoiceLog(
                id=log_id,
                merchant_id=uuid.UUID(TEST_MERCHANT_ID),
                asr_text="赊账100元",
                parsed_event={"event_type": "credit", "total_amount": 100},
                status="parsed",
            )
        )
        await s.commit()

    res = await client.post("/api/v1/voice/confirm", json={"voice_log_id": str(log_id)})
    _assert_envelope(res, 400, 40001, "赊账/回款需要客户名字，请在纠错卡补上客户名")


async def test_expense_zero_amount_gets_amount_invalid_422(client):
    """费用金额为 0（422 路径）→ 40002。"""
    res = await client.post("/api/v1/expenses", json={"amount": 0})
    _assert_envelope(res, 422, 40002, "费用金额必须在 0（不含）到 1000000 之间")


async def test_invoice_zero_amount_gets_amount_invalid_400(client):
    """发票金额为 0（400 路径）→ 40002，与 422 路径同语义同码。

    BUG-11 后发票金额与费用同口径补上限（0 < x ≤ 1000000），提示文案随之
    更新为区间形式。
    """
    res = await client.post(
        "/api/v1/expenses/invoices",
        json={"invoice_number": "T-EC-001", "amount": 0},
    )
    _assert_envelope(res, 400, 40002, "发票金额必须在 0（不含）到 1000000 之间")


async def test_waste_zero_quantity_gets_quantity_invalid(client):
    """报损数量 0 → 40003（数量越界）。"""
    res = await client.post(
        "/api/v1/ops/waste",
        json={"product_id": 1, "quantity": 0, "reason": "腐烂"},
    )
    _assert_envelope(res, 400, 40003, "报损数量必须大于0")


# ═══════════════════════════════════════════════════════════════
# 4090x 状态冲突段
# ═══════════════════════════════════════════════════════════════


async def test_waste_insufficient_stock_gets_40902(client):
    """报损超过可售库存 → 409 / 40902（detail 为动态拼接，只锁前缀语义）。"""
    res = await client.post(
        "/api/v1/ops/waste",
        json={"product_id": 1, "quantity": 999999, "reason": "腐烂"},
    )
    body = _assert_envelope(res, 409, 40902)
    assert body["detail"].startswith("库存不足，报损需要")
    assert "可用" in body["detail"]


async def test_settlement_duplicate_close_gets_40901(client):
    """日结重复关闭 → 409 / 40901（日结锁定域）。"""
    from app.routers.pos import cst_today

    url = f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close"
    first = await client.post(url)
    assert first.status_code == 200, first.text

    res = await client.post(url)
    _assert_envelope(res, 409, 40901, "该日结已关闭，不可重复关闭")


async def test_device_duplicate_serial_gets_40903(client):
    """设备序列号重复注册 → 409 / 40903（唯一冲突）。"""
    payload = {
        "device_type": "scale",
        "device_name": "测试秤",
        "serial_number": "SN-EC-40903",
    }
    first = await client.post("/api/v1/devices", json=payload)
    assert first.status_code == 200, first.text

    res = await client.post("/api/v1/devices", json=payload)
    _assert_envelope(res, 409, 40903, "该序列号已注册")


# ═══════════════════════════════════════════════════════════════
# 40301 越权 / 40101 凭证错误
# ═══════════════════════════════════════════════════════════════


async def test_staff_create_without_permission_gets_40301(client):
    """cashier 建员工（manage_staff）→ 403 / 40301。"""
    res = await client.post(
        "/api/v1/staff",
        json={"name": "越权样本", "role": "cashier", "pin_code": "123456"},
        headers={"X-Test-Token-Role": "cashier"},
    )
    _assert_envelope(res, 403, 40301, "角色 cashier 无权限执行 manage_staff")


async def test_staff_login_wrong_pin_gets_40101(client):
    """员工 PIN 码错误 → 401 / 40101（凭证错误）。"""
    created = await client.post(
        "/api/v1/staff",
        json={"name": "凭证样本", "role": "cashier", "pin_code": "123456"},
    )
    assert created.status_code == 200, created.text
    staff_id = created.json()["data"]["staff_id"]

    res = await client.post(
        "/api/v1/staff/login",
        json={"staff_id": staff_id, "pin_code": "999999"},
    )
    _assert_envelope(res, 401, 40101, "PIN 码错误")


# ═══════════════════════════════════════════════════════════════
# 默认映射不回归（未铺码的 raise 仍走状态码×100）
# ═══════════════════════════════════════════════════════════════


async def test_unpaved_404_still_default_code(client):
    """未铺码的 404（voice log 不存在）→ 默认 40400，detail 原样。"""
    res = await client.post(
        "/api/v1/voice/confirm",
        json={"voice_log_id": str(uuid.uuid4())},
    )
    _assert_envelope(res, 404, 40400, "Voice log not found")


# ═══════════════════════════════════════════════════════════════
# 模块单测：BizHTTPException / 默认映射 / 信封构造
# ═══════════════════════════════════════════════════════════════


def test_biz_http_exception_is_http_exception():
    """BizHTTPException 必须是 HTTPException 子类（既有 except/断言兼容）。"""
    exc = BizHTTPException(
        status_code=409,
        biz_code=ErrorCode.INSUFFICIENT_STOCK,
        detail="库存不足",
    )
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 409
    assert exc.detail == "库存不足"
    assert exc.biz_code == 40902
    assert isinstance(exc.biz_code, int)


def test_error_code_segment_values():
    """段内细分码取值锁定（前端契约）。"""
    assert ErrorCode.PARAM_MISSING == 40001
    assert ErrorCode.AMOUNT_INVALID == 40002
    assert ErrorCode.QUANTITY_INVALID == 40003
    assert ErrorCode.CREDENTIAL_INVALID == 40101
    assert ErrorCode.PERMISSION_DENIED == 40301
    assert ErrorCode.SETTLEMENT_LOCKED == 40901
    assert ErrorCode.INSUFFICIENT_STOCK == 40902
    assert ErrorCode.STATE_CONFLICT == 40903
    assert ErrorCode.IDEMPOTENCY_CONFLICT == 40904
    assert ErrorCode.QUOTA_EXCEEDED == 42901
    assert ErrorCode.EXTERNAL_DEPENDENCY_FAILED == 50001


def test_default_mapping_unchanged():
    """code_for_status 默认映射与铺码前一致。"""
    assert code_for_status(400) == 40000
    assert code_for_status(404) == 40400
    assert code_for_status(409) == 40900
    assert code_for_status(422) == 42200
    assert code_for_status(429) == 42900
    assert code_for_status(0) == 50000  # 非法入参绝不落到成功保留值 0


def test_error_envelope_with_biz_code():
    env = error_envelope(409, "库存不足", code=40902)
    assert env == {"code": 40902, "message": "库存不足", "detail": "库存不足"}


def test_idempotency_conflict_paved_in_source():
    """幂等冲突（40904）铺码静态确认：operations 的幂等键 raise 已携带码。

    该分支需要跨端点构造键碰撞，HTTP 层不易稳定复现，退化为源码级断言。
    """
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "app" / "routers" / "operations.py"
    text = src.read_text(encoding="utf-8")
    assert "biz_code=ErrorCode.IDEMPOTENCY_CONFLICT" in text
    assert "幂等键已被其他库存流水占用，请更换" in text
