"""演示账号密码登录 /auth/password-login — dev 门控、确定性映射、频控复用。

背景：dev mock openid 带随机盐（P1-5），wechat-login 每次新建商户，
小程序「一刷新数据就没了」；本端点登录到 settings 固定演示商户
（主键 db.get，无比较型查询面），同一账号永远回到同一摊位数据。

凭据一律从 settings 读取（默认 admin/admin123，可环境变量覆盖），
测试同时验证「settings 即真相源」。
"""

from __future__ import annotations

import pytest

from app.config import settings


async def _login(client, username=None, password=None):
    return await client.post(
        "/api/v1/auth/password-login",
        json={
            "username": settings.demo_login_username if username is None else username,
            "password": settings.demo_login_password if password is None else password,
        },
    )


@pytest.mark.asyncio
async def test_password_login_success_and_deterministic(client, db_session):
    """正确凭据 → 200；重复登录落在同一商户（确定性映射，is_new=False）。"""
    r1 = await _login(client)
    assert r1.status_code == 200
    d1 = r1.json()["data"]
    assert d1["token"]
    assert d1["merchant"]["id"]
    # 首次登录按 settings.demo_merchant_id 定位（dev 库通常已预建），
    # 若库中不存在会按主键补建 → is_new 可能为 True；第二次必须已存在。
    r2 = await _login(client)
    assert r2.status_code == 200
    d2 = r2.json()["data"]
    assert d2["merchant"]["id"] == d1["merchant"]["id"]
    assert d2["is_new"] is False
    # 固定映射到配置的演示商户
    assert d2["merchant"]["id"] == settings.demo_merchant_id


@pytest.mark.asyncio
async def test_password_login_wrong_credentials_401(client):
    r = await _login(client, password=settings.demo_login_password + "x")
    assert r.status_code == 401
    assert "用户名或密码错误" in r.json()["detail"]

    r = await _login(client, username=settings.demo_login_username + "x")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_password_login_username_charset_422(client):
    """schema 白名单：账号含特殊字符 → 422（派生标识字符集受控）。"""
    r = await _login(client, username="demo'; DROP--")
    assert r.status_code == 422
    r = await _login(client, username="   ")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_password_login_gated_off_in_production(client, monkeypatch):
    """生产 fail-closed：非 dev/test 或未开 debug → 403，绝不暴露后门。"""
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "debug", False)
    r = await _login(client)
    assert r.status_code == 403

    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "debug", False)
    r = await _login(client)
    assert r.status_code == 403
