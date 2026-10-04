"""P0-1（九轮审计）：多摊位主体校验（openid claim）提权回归。

攻击链（修复前）：
  member 兑换邀请码 → switch-merchant 拿到目标商户的 owner 语义 token
  （role=owner、无 staff_id）→ _ensure_wechat_principal 只看 role/staff_id，
  判定通过 → member 可列出/切换/签码摊主的全部摊位（二段提权），且从
  商户行取 wechat_openid 断言身份后等同冒充摊主微信本人。

修复后：
  - 三处签发点（wechat-login / refresh / switch-merchant）把请求者真实
    openid 写入 JWT 的 openid claim；
  - _ensure_wechat_principal 要求 claim == 当前商户行 wechat_openid
    （= 摊主本人）；member 切换后的 token（openid=自己 ≠ 商户 owner
    openid）在 merchants/switch/bindings/* 全部 403 —— member 只能日常经营；
  - refresh 原样轮转 openid claim，member 语义跨刷新保持。
"""

import sys
import uuid
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest  # noqa: E402

from app.models.merchant import Merchant  # noqa: E402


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


async def _member_context_token(client, monkeypatch, db_session) -> tuple[str, str]:
    """构造 P0-1 攻击前置：B 兑换 A 的邀请码后 switch 到 A 的摊位。

    另种 D 摊位 + binding(摊主 openid, D)：摊主本人经 binding 也可进 D。
    修复前 member 持 A 的 owner 语义 token 时以「摊主 openid」为主体，
    可列出并切进 D（二段提权接管摊主全部可用摊位）。

    返回 (member 切换后的 token, D 的 id)。
    """
    data_a = await _login(client, monkeypatch, "openid-pr-A")
    data_b = await _login(client, monkeypatch, "openid-pr-B")
    id_a1 = data_a["merchant"]["id"]

    # 摊主 A 另有一个经 binding 归属的摊位 D（wechat_openid 唯一约束下，
    # 多摊位的 member 归属走 merchant_bindings，此处模拟摊主的全部可用摊位）
    from app.models.merchant_binding import MerchantBinding

    async with db_session() as session:
        stall_d = Merchant(name="摊主可进的另一摊位", wechat_openid="openid-pr-D", role="owner")
        session.add(stall_d)
        await session.flush()
        session.add(MerchantBinding(wechat_openid="openid-pr-A", merchant_id=stall_d.id))
        await session.commit()
        id_d = str(stall_d.id)

    invite = await client.post("/api/v1/auth/bindings/invite", headers=_auth(data_a["token"]))
    assert invite.status_code == 200, invite.text
    code = invite.json()["data"]["code"]

    redeem = await client.post(
        "/api/v1/auth/bindings/redeem", json={"code": code}, headers=_auth(data_b["token"])
    )
    assert redeem.status_code == 200, redeem.text

    # 第一段：member 用**自己商户的 owner token** 切换（binding 允许）→ 200
    switch = await client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": id_a1},
        headers=_auth(data_b["token"]),
    )
    assert switch.status_code == 200, switch.text
    return switch.json()["data"]["token"], id_d


# ── 二段提权：member 切换上下文进不了管理端点 ──────────────────


async def test_member_switch_then_all_manage_endpoints_403(auth_client, monkeypatch, db_session):
    """member 兑换→switch 后：列/切/签码/绑定列表全部 403，日常经营可用。"""
    member_token, id_d = await _member_context_token(auth_client, monkeypatch, db_session)

    # 日常经营不受影响：/me 仍可访问（身份已是目标商户）
    me = await auth_client.get("/api/v1/auth/me", headers=_auth(member_token))
    assert me.status_code == 200

    # 列摊主的摊位 → 403
    listed = await auth_client.get("/api/v1/auth/merchants", headers=_auth(member_token))
    assert listed.status_code == 403
    assert "仅摊主本人" in listed.json()["detail"]

    # 切到摊主经 binding 可进的**另一**摊位（二段提权核心动作）→ 403
    pivot = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": id_d},
        headers=_auth(member_token),
    )
    assert pivot.status_code == 403

    # 在摊主摊位上签邀请码（可再拉人/自我扩散）→ 403
    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(member_token))
    assert invite.status_code == 403

    # 绑定列表 → 403
    bindings = await auth_client.get("/api/v1/auth/bindings", headers=_auth(member_token))
    assert bindings.status_code == 403

    # 兑换新邀请码 → 403
    redeem = await auth_client.post(
        "/api/v1/auth/bindings/redeem",
        json={"code": "ANYCODE00000"},
        headers=_auth(member_token),
    )
    assert redeem.status_code == 403


async def test_refresh_keeps_member_principal_blocked(auth_client, monkeypatch, db_session):
    """member 切换 token 经 /auth/refresh 轮转后，openid claim 保留 → 仍 403。"""
    member_token, _ = await _member_context_token(auth_client, monkeypatch, db_session)

    refreshed = await auth_client.post("/api/v1/auth/refresh", headers=_auth(member_token))
    assert refreshed.status_code == 200, refreshed.text
    new_token = refreshed.json()["data"]["token"]
    # 旧 token 已被轮转吊销，新 token 仍带 member 本人 openid → 管理端点照旧 403
    listed = await auth_client.get("/api/v1/auth/merchants", headers=_auth(new_token))
    assert listed.status_code == 403


# ── 摊主本人：切换自己的摊位后管理端点仍可用 ──────────────────


async def test_owner_switch_own_stall_keeps_management(auth_client, monkeypatch, db_session):
    """摊主本人 switch（owner 归属路径）后管理端点仍可用。

    wechat_openid 有 UNIQUE 约束，摊主本人的 owner 归属摊位唯一；
    「切到自己的摊位」走 target.wechat_openid == 请求者 openid 的 owner
    分支，签出的 token openid 与商户行一致 → 管理端点照常 200。
    """
    data = await _login(auth_client, monkeypatch, "openid-pr-owner")
    id_m1 = data["merchant"]["id"]

    switch = await auth_client.post(
        "/api/v1/auth/switch-merchant",
        json={"merchant_id": id_m1},
        headers=_auth(data["token"]),
    )
    assert switch.status_code == 200, switch.text
    owner_token = switch.json()["data"]["token"]

    me = await auth_client.get("/api/v1/auth/me", headers=_auth(owner_token))
    assert me.status_code == 200
    assert me.json()["data"]["id"] == id_m1

    listed = await auth_client.get("/api/v1/auth/merchants", headers=_auth(owner_token))
    assert listed.status_code == 200, listed.text

    invite = await auth_client.post("/api/v1/auth/bindings/invite", headers=_auth(owner_token))
    assert invite.status_code == 200, invite.text

    # refresh 后同样保持摊主本人语义
    refreshed = await auth_client.post("/api/v1/auth/refresh", headers=_auth(owner_token))
    assert refreshed.status_code == 200
    listed2 = await auth_client.get(
        "/api/v1/auth/merchants", headers=_auth(refreshed.json()["data"]["token"])
    )
    assert listed2.status_code == 200


# ── 过渡期回退：无 openid claim 的手工签发 token 保持旧行为 ──────


async def test_handmade_token_without_claim_transition_allowed(auth_client, db_session):
    """worker/测试手工签的 token（无 openid claim）走过渡期判定：

    商户行 wechat_openid 非空 + owner 语义 → 等价旧行为放行（见
    _ensure_wechat_principal docstring）；员工 token（staff_id）仍 403。
    """
    from app.core.security import create_access_token
    from app.models.staff import StaffMember

    async with db_session() as session:
        merchant = Merchant(name="过渡期商户", wechat_openid="openid-legacy", role="owner")
        session.add(merchant)
        await session.flush()
        staff = StaffMember(
            merchant_id=merchant.id, name="旧收银员", role="cashier", is_active=True
        )
        session.add(staff)
        await session.commit()
        owner_token = create_access_token(merchant.id, "owner")
        staff_token = create_access_token(merchant.id, role="cashier", staff_id=staff.id)

    listed = await auth_client.get("/api/v1/auth/merchants", headers=_auth(owner_token))
    assert listed.status_code == 200

    denied = await auth_client.get("/api/v1/auth/merchants", headers=_auth(staff_token))
    assert denied.status_code == 403


async def test_switched_token_carries_member_openid_claim(auth_client, monkeypatch, db_session):
    """签发面回归：switch 发出的 token 解码后 openid == 请求者本人 openid。"""
    from app.core.security import decode_access_token

    member_token, _ = await _member_context_token(auth_client, monkeypatch, db_session)
    payload = decode_access_token(member_token)
    # sub/role 是摊主商户的 owner 语义，openid 仍是 member 本人
    assert payload["role"] == "owner"
    assert payload.get("staff_id") is None
    assert payload["openid"] == "openid-pr-B"

    # 登录签发的 token 也带真实 openid
    data = await _login(auth_client, monkeypatch, "openid-pr-claim-login")
    login_payload = decode_access_token(data["token"])
    assert login_payload["openid"] == "openid-pr-claim-login"
