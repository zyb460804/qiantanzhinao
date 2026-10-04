"""多摊位 MVP 集成测试：同一微信号绑定/切换多个商户。

覆盖：
  - 登录响应 data.merchants（新用户长度 1、owner、is_current）
  - invite → redeem 全流程后可用商户长度 2（owner ∪ member）
  - switch-merchant 签发目标商户 token，/me 验证身份切换生效
  - switch 无归属 merchant_id → 404（不泄漏存在性）
  - 过期 / 已被他人使用的邀请码 → 400
  - 重复 redeem（含 owner 自兑）幂等，binding 不重复
  - invite 60s 幂等节流：重复签发返回同一 code
  - 员工 token 不得管理多摊位（403，防跨摊位提权）

手法（参考 tests/test_auth_api.py）：auth_client 走真实 JWT 链路；
登录随机性用 monkeypatch wechat_code2session 固定 openid；不经过登录
的用例直接种 Merchant 行 + create_access_token 铸 token。
"""

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.core.security import create_access_token  # noqa: E402
from app.models.merchant import Merchant  # noqa: E402
from app.models.merchant_binding import BindingInvite, MerchantBinding  # noqa: E402


pytestmark = pytest.mark.asyncio


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _login(client, monkeypatch, openid: str) -> dict:
    """固定 openid 完成微信登录，返回响应 data（token/merchant/merchants）。"""

    async def fake_code2session(code: str) -> str:
        return openid

    monkeypatch.setattr("app.routers.auth.wechat_code2session", fake_code2session)
    resp = await client.post("/api/v1/auth/wechat-login", json={"code": "any-code"})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _now() -> datetime:
    """naive UTC，与路由侧 _utcnow_naive 同约定。"""
    return datetime.now(UTC).replace(tzinfo=None)


# ── 登录响应兼容性 + merchants 数组 ──────────────────────────


async def test_login_response_fields_unchanged(auth_client, monkeypatch):
    """既有字段（token/expires_in/is_new/merchant）原样保留，仅追加 merchants。"""
    data = await _login(auth_client, monkeypatch, "openid-multi-compat")
    assert data["token"]
    assert data["expires_in"] > 0
    assert data["is_new"] is True
    m = data["merchant"]
    assert set(m.keys()) == {"id", "name", "role", "business_type", "location"}
    assert m["role"] == "owner"


async def test_new_user_login_has_single_owner_merchant(auth_client, monkeypatch):
    """全新用户：merchants 长度 1，owner 角色，is_current 指向登录商户。"""
    data = await _login(auth_client, monkeypatch, "openid-multi-1")
    merchants = data["merchants"]
    assert isinstance(merchants, list)
    assert len(merchants) == 1
    entry = merchants[0]
    assert entry["merchant_id"] == data["merchant"]["id"]
    assert entry["role"] == "owner"
    assert entry["is_current"] is True


async def test_merchants_endpoint_requires_auth(auth_client):
    resp = await auth_client.get("/api/v1/auth/merchants")
    assert resp.status_code == 401


# ── invite → redeem → switch 全流程 ──────────────────────────


async def test_invite_redeem_flow_merchants_len_2(auth_client, monkeypatch):
    """A 签码、B 兑换后：B 的可用商户 = 自己（owner）+ A（member）。"""
    data_a = await _login(auth_client, monkeypatch, "openid-multi-A")
    data_b = await _login(auth_client, monkeypatch, "openid-multi-B")
    token_a, token_b = data_a["token"], data_b["token"]
    id_a, id_b = data_a["merchant"]["id"], data_b["merchant"]["id"]

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(token_a))
    assert invite.status_code == 200, invite.text
    code = invite.json()["data"]["code"]
    assert code and invite.json()["data"]["expires_at"]

    redeem = await auth_client.post(
        "/api/v1/auth/bindings/redeem", json={"code": code}, headers=_auth(token_b)
    )
    assert redeem.status_code == 200, redeem.text
    merchants = redeem.json()["data"]["merchants"]
    assert len(merchants) == 2
    roles = {e["merchant_id"]: e["role"] for e in merchants}
    assert roles[id_a] == "member"
    assert roles[id_b] == "owner"

    # 独立端点复核：GET /auth/merchants
    listed = await auth_client.get("/api/v1/auth/merchants", headers=_auth(token_b))
    assert listed.status_code == 200
    entries = listed.json()["data"]
    assert len(entries) == 2
    current = [e for e in entries if e["is_current"]]
    assert len(current) == 1
    assert current[0]["merchant_id"] == id_b  # token 未变，仍是 B

    # GET /auth/bindings 只列 member 绑定
    bindings = await auth_client.get("/api/v1/auth/bindings", headers=_auth(token_b))
    assert bindings.status_code == 200
    rows = bindings.json()["data"]
    assert len(rows) == 1
    assert rows[0]["merchant_id"] == id_a


async def test_switch_merchant_issues_target_token(auth_client, monkeypatch):
    """B 兑换后切到 A：新 token 访问 /me 身份是 A，响应结构与 login 一致。"""
    data_a = await _login(auth_client, monkeypatch, "openid-sw-A")
    data_b = await _login(auth_client, monkeypatch, "openid-sw-B")
    id_a = data_a["merchant"]["id"]

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(data_a["token"]))
    code = invite.json()["data"]["code"]
    assert (
        await auth_client.post(
            "/api/v1/auth/bindings/redeem",
            json={"code": code},
            headers=_auth(data_b["token"]),
        )
    ).status_code == 200

    switch = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": id_a},
        headers=_auth(data_b["token"]),
    )
    assert switch.status_code == 200, switch.text
    sw = switch.json()["data"]
    # 响应结构与 login 一致（同字段集，merchants 内 is_current 指向目标）
    assert set(sw.keys()) == {
        "token",
        "expires_in",
        "is_new",
        "merchant",
        "merchants",
    }
    assert sw["merchant"]["id"] == id_a
    assert sw["is_new"] is False
    current = [e for e in sw["merchants"] if e["is_current"]]
    assert len(current) == 1 and current[0]["merchant_id"] == id_a

    me = await auth_client.get("/api/v1/auth/me", headers=_auth(sw["token"]))
    assert me.status_code == 200
    assert me.json()["data"]["id"] == id_a


async def test_switch_without_membership_404(auth_client, monkeypatch):
    """无归属目标 → 404，与不存在商户同文案（不泄漏存在性）。"""
    data_b = await _login(auth_client, monkeypatch, "openid-sw-nobind")
    data_c = await _login(auth_client, monkeypatch, "openid-sw-c")  # 无关商户 C
    token_b = data_b["token"]

    # 1) 存在但无归属
    resp = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": data_c["merchant"]["id"]},
        headers=_auth(token_b),
    )
    assert resp.status_code == 404

    # 2) 不存在的 UUID
    resp = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": str(uuid.uuid4())},
        headers=_auth(token_b),
    )
    assert resp.status_code == 404

    # 3) 非法 UUID（防 422 泄漏参数形态差异）
    resp = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": "not-a-uuid"},
        headers=_auth(token_b),
    )
    assert resp.status_code == 404


# ── 邀请码：幂等节流 / 过期 / 已用 ───────────────────────────


async def test_invite_reuse_within_window(auth_client, monkeypatch):
    """60s 内重复签发返回同一 code。"""
    data = await _login(auth_client, monkeypatch, "openid-inv-throttle")

    first = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(data["token"]))
    assert first.status_code == 200
    second = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(data["token"]))
    assert second.status_code == 200
    assert first.json()["data"]["code"] == second.json()["data"]["code"]


async def test_expired_invite_rejected_400(auth_client, db_session):
    """过期 code → 400「邀请码已过期」（直接种数据绕开登录随机性）。"""
    now = _now()
    async with db_session() as session:
        inviter = Merchant(name="摊位甲", wechat_openid="openid-exp-inviter", role="owner")
        redeemer = Merchant(name="摊位乙", wechat_openid="openid-exp-redeemer", role="owner")
        session.add_all([inviter, redeemer])
        await session.flush()
        session.add(
            BindingInvite(
                merchant_id=inviter.id,
                code="EXPIREDCODE",
                expires_at=now - timedelta(minutes=1),
                created_at=now - timedelta(minutes=11),
            )
        )
        await session.commit()
        redeemer_token = create_access_token(redeemer.id, redeemer.role)

    resp = await auth_client.post(
        "/api/v1/auth/bindings/redeem",
        json={"code": "EXPIREDCODE"},
        headers=_auth(redeemer_token),
    )
    assert resp.status_code == 400
    assert "过期" in resp.json()["detail"]


async def test_used_invite_by_other_rejected_400(auth_client, db_session):
    """已被他人使用的 code → 400「邀请码已被使用」。"""
    now = _now()
    async with db_session() as session:
        inviter = Merchant(name="摊位甲", wechat_openid="openid-used-inviter", role="owner")
        redeemer = Merchant(name="摊位乙", wechat_openid="openid-used-redeemer", role="owner")
        session.add_all([inviter, redeemer])
        await session.flush()
        session.add(
            BindingInvite(
                merchant_id=inviter.id,
                code="USEDCODE0001",
                expires_at=now + timedelta(minutes=10),
                used_at=now - timedelta(minutes=1),  # 已被别人兑走
                created_at=now - timedelta(minutes=2),
            )
        )
        await session.commit()
        redeemer_token = create_access_token(redeemer.id, redeemer.role)

    resp = await auth_client.post(
        "/api/v1/auth/bindings/redeem",
        json={"code": "USEDCODE0001"},
        headers=_auth(redeemer_token),
    )
    assert resp.status_code == 400
    assert "已被使用" in resp.json()["detail"]


async def test_unknown_invite_rejected_400(auth_client, db_session):
    """不存在的 code → 400。"""
    async with db_session() as session:
        redeemer = Merchant(name="摊位乙", wechat_openid="openid-unknown-redeemer", role="owner")
        session.add(redeemer)
        await session.commit()
        token = create_access_token(redeemer.id, redeemer.role)

    resp = await auth_client.post(
        "/api/v1/auth/bindings/redeem",
        json={"code": "NOSUCHCODE00"},
        headers=_auth(token),
    )
    assert resp.status_code == 400
    assert "无效" in resp.json()["detail"]


# ── redeem 幂等 ──────────────────────────────────────────────


async def test_duplicate_redeem_idempotent(auth_client, monkeypatch, db_session):
    """同一 code 重复兑换：两次都 200，binding 仅一条。"""
    data_a = await _login(auth_client, monkeypatch, "openid-dup-A")
    data_b = await _login(auth_client, monkeypatch, "openid-dup-B")

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(data_a["token"]))
    code = invite.json()["data"]["code"]

    first = await auth_client.post(
        "/api/v1/auth/bindings/redeem", json={"code": code}, headers=_auth(data_b["token"])
    )
    assert first.status_code == 200, first.text
    assert len(first.json()["data"]["merchants"]) == 2

    second = await auth_client.post(
        "/api/v1/auth/bindings/redeem", json={"code": code}, headers=_auth(data_b["token"])
    )
    assert second.status_code == 200, second.text  # 幂等成功，不是 400
    assert len(second.json()["data"]["merchants"]) == 2

    async with db_session() as session:
        count = await session.scalar(select(func.count(MerchantBinding.id)))
    assert count == 1


async def test_redeem_own_merchant_idempotent(auth_client, monkeypatch, db_session):
    """owner 兑换自己商户的邀请码：幂等成功，不建 binding。"""
    data = await _login(auth_client, monkeypatch, "openid-self-redeem")

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(data["token"]))
    code = invite.json()["data"]["code"]

    resp = await auth_client.post(
        "/api/v1/auth/bindings/redeem", json={"code": code}, headers=_auth(data["token"])
    )
    assert resp.status_code == 200, resp.text
    merchants = resp.json()["data"]["merchants"]
    assert len(merchants) == 1  # 仍只有自己的 owner 商户

    async with db_session() as session:
        count = await session.scalar(select(func.count(MerchantBinding.id)))
    assert count == 0


# ── 员工 token 防提权 ────────────────────────────────────────


async def test_staff_token_cannot_manage_bindings(auth_client, monkeypatch, db_session):
    """收银员 token 不得签码/切换/兑换（否则可跨摊位拿 owner token）。"""
    from app.models.staff import StaffMember

    data = await _login(auth_client, monkeypatch, "openid-staff-multi")
    merchant_id = uuid.UUID(data["merchant"]["id"])

    async with db_session() as session:
        staff = StaffMember(
            merchant_id=merchant_id,
            name="测试收银员",
            role="cashier",
            pin_code="1234",
            is_active=True,
        )
        session.add(staff)
        await session.commit()
        await session.refresh(staff)
        staff_id = str(staff.id)

    login = await auth_client.post(
        "/api/v1/staff/login",
        json={"staff_id": staff_id, "pin_code": "1234"},
        headers=_auth(data["token"]),
    )
    assert login.status_code == 200, login.text
    staff_token = login.json()["data"]["token"]

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(staff_token))
    assert invite.status_code == 403

    switch = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": data["merchant"]["id"]},
        headers=_auth(staff_token),
    )
    assert switch.status_code == 403

    redeem = await auth_client.post(
        "/api/v1/auth/bindings/redeem",
        json={"code": "ANYCODE00000"},
        headers=_auth(staff_token),
    )
    assert redeem.status_code == 403

    merchants = await auth_client.get("/api/v1/auth/merchants", headers=_auth(staff_token))
    assert merchants.status_code == 403
