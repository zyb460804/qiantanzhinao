"""演示账号凭据校验（纯常数时间比较，无任何 DB 依赖）。

账号/密码来自 settings（DEMO_LOGIN_USERNAME / DEMO_LOGIN_PASSWORD，
默认 admin/admin123，可环境变量覆盖），仅限开发环境由路由层门控调用。
"""

from __future__ import annotations

import secrets

from app.config import settings


def verify_demo_credentials(username: str, password: str) -> bool:
    """常数时间比较演示账号凭据，防时序侧信道。"""
    user_ok = secrets.compare_digest(username, settings.demo_login_username)
    pass_ok = secrets.compare_digest(password, settings.demo_login_password)
    return user_ok and pass_ok
