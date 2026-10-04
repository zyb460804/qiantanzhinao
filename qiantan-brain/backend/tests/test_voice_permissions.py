"""P1-1（九轮审计）：voice confirm/correct 按事件类型的权限门禁测试。

缺口（修复前）：/voice/confirm 与 /voice/correct 只要求登录，任意员工可先
correct 改 party_name/is_repay，再 confirm 直写 CustomerReceivable 销账客户
欠款；waste/purchase/expense 同理可被无权角色入账。

修复后（_VOICE_EVENT_PERMISSIONS，权限名取自 ROLE_PERMISSIONS）：
  credit   → credit_sale     （owner/manager/cashier）
  waste    → record_waste    （owner/manager/stocker）
  purchase → purchase_confirm（owner/manager/purchaser）
  sale     → credit_sale     （矩阵无 record_sale；credit_sale 持有集=收银组）
  expense  → credit_sale     （金额进利润口径，与 sale 同级收银门槛）

手法：auth_client 走真实 JWT；owner token 直接签发，员工 token 经
/api/v1/staff/login（PIN 登录，参考 tests/test_staff_permissions.py）取得，
确保拦截发生在生产链路（token staff_id claim → _resolve_operator_role）。
"""

import sys
import uuid
from decimal import Decimal
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402
from tests.conftest import TEST_MERCHANT_ID  # noqa: E402

from app.core.security import create_access_token  # noqa: E402
from app.models.staff import StaffMember  # noqa: E402
from app.models.voice import VoiceLog  # noqa: E402
from app.services.batch import create_batch  # noqa: E402


pytestmark = pytest.mark.asyncio

MERCHANT_ID = uuid.UUID(TEST_MERCHANT_ID)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_staff(db_session, role: str, pin: str = "1234") -> str:
    """种一个带 PIN 的在职员工，返回 staff_id（供 /staff/login）。"""
    async with db_session() as session:
        s = StaffMember(
            merchant_id=MERCHANT_ID,
            name=f"语音权限-{role}",
            role=role,
            is_active=True,
            pin_code=pin,
        )
        session.add(s)
        await session.commit()
        await session.refresh(s)
        return str(s.id)


async def _staff_token(auth_client, db_session, role: str) -> str:
    """owner token + PIN 换员工 token（真实 JWT 链路）。"""
    owner_token = create_access_token(MERCHANT_ID, "owner")
    sid = await _seed_staff(db_session, role)
    resp = await auth_client.post(
        "/api/v1/staff/login",
        json={"staff_id": sid, "pin_code": "1234"},
        headers=_auth(owner_token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["token"]


async def _seed_voice_log(db_session, parsed_event: dict) -> str:
    """直接种一条 parsed 状态的 VoiceLog，返回 id。"""
    async with db_session() as session:
        log = VoiceLog(
            merchant_id=MERCHANT_ID,
            asr_text="语音权限测试",
            parsed_event=parsed_event,
            status="parsed",
        )
        session.add(log)
        await session.commit()
        await session.refresh(log)
        return str(log.id)


async def _seed_stock(db_session, quantity=100):
    """给白菜补批次库存（sale/waste confirm 需要 FIFO 可消耗）。"""
    async with db_session() as session:
        await create_batch(
            session,
            MERCHANT_ID,
            1,
            "白菜",
            f"白菜-perm-{uuid.uuid4().hex[:6]}",
            Decimal(str(quantity)),
        )
        await session.commit()


# ── credit：改客户欠款本的最高危路径 ──────────────────────────


async def test_stocker_confirm_credit_403(auth_client, db_session):
    """无 credit_sale 的员工（stocker）confirm 赊账 → 403（审计原文场景）。"""
    token = await _staff_token(auth_client, db_session, "stocker")
    log_id = await _seed_voice_log(
        db_session,
        {"event_type": "credit", "party_name": "老王", "total_amount": 20},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 403
    assert "credit_sale" in resp.json()["detail"]


async def test_stocker_correct_credit_403(auth_client, db_session):
    """correct 同级拦截：stocker 改 party_name/is_repay 的前置路径也封死。"""
    token = await _staff_token(auth_client, db_session, "stocker")
    log_id = await _seed_voice_log(
        db_session,
        {"event_type": "credit", "party_name": "老王", "total_amount": 20},
    )
    resp = await auth_client.post(
        "/api/v1/voice/correct",
        json={
            "voice_log_id": log_id,
            "corrections": {"party_name": "李四", "is_repay": True},
        },
        headers=_auth(token),
    )
    assert resp.status_code == 403


async def test_owner_confirm_credit_200(auth_client, db_session):
    """owner 全权限：confirm 赊账直写欠款本成功。"""
    token = create_access_token(MERCHANT_ID, "owner")
    log_id = await _seed_voice_log(
        db_session,
        {"event_type": "credit", "party_name": "老王", "total_amount": 20},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["event_type"] == "credit"


async def test_cashier_confirm_credit_200(auth_client, db_session):
    """cashier 持有 credit_sale（收银组职责含赊账）→ 允许。"""
    token = await _staff_token(auth_client, db_session, "cashier")
    log_id = await _seed_voice_log(
        db_session,
        {"event_type": "credit", "party_name": "老王", "total_amount": 20},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text


# ── sale：收银级门槛（credit_sale 持有集 = owner/manager/cashier）────


async def test_cashier_confirm_sale_200(auth_client, db_session):
    """cashier confirm sale（矩阵允许：收银组）→ 200。"""
    await _seed_stock(db_session)
    token = await _staff_token(auth_client, db_session, "cashier")
    log_id = await _seed_voice_log(
        db_session,
        {
            "event_type": "sale",
            "product": "白菜",
            "quantity": 2,
            "unit": "斤",
            "unit_price": 2,
            "total_amount": 4,
        },
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text


async def test_stocker_confirm_sale_403(auth_client, db_session):
    """非收银组员工（stocker）confirm sale → 403。"""
    token = await _staff_token(auth_client, db_session, "stocker")
    log_id = await _seed_voice_log(
        db_session,
        {"event_type": "sale", "product": "白菜", "quantity": 2, "total_amount": 4},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 403


# ── waste / purchase / expense：矩阵其余分支 ──────────────────


async def test_stocker_confirm_waste_200_and_cashier_403(auth_client, db_session):
    """record_waste：stocker 允许、cashier 拒绝（矩阵正反向）。"""
    token_stocker = await _staff_token(auth_client, db_session, "stocker")
    log_ok = await _seed_voice_log(
        db_session,
        {"event_type": "waste", "product": "白菜", "quantity": 1, "total_amount": 2},
    )
    await _seed_stock(db_session)
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_ok}, headers=_auth(token_stocker)
    )
    assert resp.status_code == 200, resp.text

    token_cashier = await _staff_token(auth_client, db_session, "cashier")
    log_deny = await _seed_voice_log(
        db_session,
        {"event_type": "waste", "product": "白菜", "quantity": 1, "total_amount": 2},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_deny}, headers=_auth(token_cashier)
    )
    assert resp.status_code == 403
    assert "record_waste" in resp.json()["detail"]


async def test_purchase_confirm_matrix(auth_client, db_session):
    """purchase_confirm：purchaser 允许、cashier 拒绝。"""
    token_purchaser = await _staff_token(auth_client, db_session, "purchaser")
    log_ok = await _seed_voice_log(
        db_session,
        {
            "event_type": "purchase",
            "product": "白菜",
            "quantity": 10,
            "unit": "斤",
            "unit_cost": 2,
            "total_amount": 20,
        },
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_ok}, headers=_auth(token_purchaser)
    )
    assert resp.status_code == 200, resp.text

    token_cashier = await _staff_token(auth_client, db_session, "cashier")
    log_deny = await _seed_voice_log(
        db_session,
        {"event_type": "purchase", "product": "白菜", "quantity": 10, "total_amount": 20},
    )
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_deny}, headers=_auth(token_cashier)
    )
    assert resp.status_code == 403
    assert "purchase_confirm" in resp.json()["detail"]


async def test_stocker_confirm_expense_403(auth_client, db_session):
    """expense 与 sale 同级（收银门槛）：stocker → 403，防灌费用扭曲利润口径。"""
    token = await _staff_token(auth_client, db_session, "stocker")
    log_id = await _seed_voice_log(db_session, {"event_type": "expense", "total_amount": 30})
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 403


async def test_owner_confirm_expense_200(auth_client, db_session):
    """owner confirm expense → 200（回归：宽松角色不受影响）。"""
    token = create_access_token(MERCHANT_ID, "owner")
    log_id = await _seed_voice_log(db_session, {"event_type": "expense", "total_amount": 30})
    resp = await auth_client.post(
        "/api/v1/voice/confirm", json={"voice_log_id": log_id}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["event_type"] == "expense"
