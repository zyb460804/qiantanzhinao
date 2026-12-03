"""R5 · P-01 并发写 preferences 丢更新修复的回归测试。

验证 auth.update_preferences 在事务内对商户行加 FOR UPDATE 行锁、并基于
「锁内读到的最新 preferences」做增量合并后：

1. 两个交错 PUT 各改不同字段，最终两个字段都保留（P-01 回归钉子）；
2. 单次 PUT 全字段往返不变、旧 preferences / 未知历史键兼容；
3. zones / zone_assignments 非法值仍 422（R2 契约不回归）；
4. 租户隔离：A 商户 PUT 不影响 B，且请求体伪造 merchant_id 被忽略。

测试口径与局限（如实说明，不伪造并发）：
- fixtures 用内存 SQLite（StaticPool + :memory:，单连接）。SQLAlchemy 的
  SQLite 方言静默忽略 FOR UPDATE，无法构造两个真正并发的事务；
- 因此并发正确性**不靠真并发证明**，而用「显式模拟 read-modify-write 交错」：
  在同一 session 内，A 请求注入的 merchant 对象持旧快照 P0，B 请求用
  Core UPDATE（synchronize_session=False，绕过 ORM identity map）模拟
  「另一事务已提交 P1」，随后 A 才执行写入 —— 这正是丢更新的触发条件。
  修复后 A 的锁内 SELECT（populate_existing=True）强制刷新为 P1 再合并，
  两个字段都保留；若回退修复（去掉锁内重载），该用例必失败。
  测试内的「旧实现对照」断言用于证明该交错场景确有鉴别力。
- HTTP 层用例走 client fixture 验证对外形状 / 错误码 / 租户隔离，均为
  顺序请求，不宣称是并发。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import update
from tests.conftest import TEST_MERCHANT_ID

from app.models.merchant import Merchant
from app.routers.auth import update_preferences


pytestmark = pytest.mark.asyncio

MID = uuid.UUID(TEST_MERCHANT_ID)
ZONES = [{"id": "veg", "name": "蔬菜区"}, {"id": "meat", "name": "肉类区"}]
ASSIGNMENTS = {"1": "veg", "2": "meat"}

# 初始偏好 P0：含旧键、R2 空分区、以及任意历史/额外键（含 N9 相关扩展）。
P0 = {
    "voice_dialect": "mandarin",
    "business_hours": "morning",
    "merchant_city": "上海",
    "risk_profile": "neutral",
    "daily_revenue_target": 0,
    "zones": [],
    "zone_assignments": {},
    "cert_expiry_reminder_days": 30,
}


def _headers():
    return {"X-Test-Merchant-Id": str(uuid.uuid4())}


async def _force_prefs(db, prefs):
    """绕过 ORM identity map 写 preferences，模拟「另一事务已提交」。

    synchronize_session=False 确保不刷新当前 session 已加载的 merchant 实例，
    从而制造「注入对象持旧快照、DB 已是新值」的并发交错条件。
    """
    await db.execute(
        update(Merchant)
        .where(Merchant.id == MID)
        .values(preferences=prefs)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


class TestInterleavedConcurrency:
    """P-01 回归钉子：交错 read-modify-write 后两个字段都保留。"""

    async def test_profile_then_zones_both_kept(self, db_session):
        sf = db_session
        async with sf() as s:
            await _force_prefs(s, dict(P0))

        a_zones = [{"id": "veg", "name": "蔬菜区"}]
        async with sf() as s:
            # A 请求：get_current_merchant 注入 merchant（P0），持旧快照
            a_merchant = await s.get(Merchant, MID)
            assert dict(a_merchant.preferences) == P0

            # 交错：B 请求（saveProfile）在「另一事务」提交 P1
            p1 = dict(P0)
            p1.update({
                "daily_revenue_target": 8888.0,
                "merchant_city": "北京",
                "voice_dialect": "cantonese",
            })
            await _force_prefs(s, p1)
            # 注入对象仍是 P0 —— 丢更新的触发条件成立
            assert dict(a_merchant.preferences) == P0

            # 对照：复刻旧实现（基于注入对象旧快照整份覆盖）→ 必丢 B 的改动
            legacy = dict(a_merchant.preferences or {})
            legacy["zones"] = a_zones
            assert legacy["daily_revenue_target"] == 0
            assert legacy["merchant_city"] == "上海"

            # A 请求真正执行（修复后端点）：改 zones
            resp = await update_preferences(
                body={"zones": a_zones}, merchant=a_merchant, db=s, _role=None
            )
            assert resp["code"] == 0

        async with sf() as s:
            prefs = (await s.get(Merchant, MID)).preferences
        assert prefs["zones"] == a_zones                      # A 的改动
        assert prefs["daily_revenue_target"] == 8888.0        # B 的改动
        assert prefs["merchant_city"] == "北京"
        assert prefs["voice_dialect"] == "cantonese"
        assert prefs["cert_expiry_reminder_days"] == 30        # 旧键保留
        assert prefs["business_hours"] == "morning"

    async def test_zones_then_profile_both_kept(self, db_session):
        """反向交错：B 先提交 zones，A 持旧快照改 profile，zones 不丢。"""
        sf = db_session
        async with sf() as s:
            await _force_prefs(s, dict(P0))

        async with sf() as s:
            a_merchant = await s.get(Merchant, MID)
            assert dict(a_merchant.preferences) == P0

            p1 = dict(P0)
            p1["zones"] = ZONES
            p1["zone_assignments"] = ASSIGNMENTS
            await _force_prefs(s, p1)
            assert dict(a_merchant.preferences) == P0

            resp = await update_preferences(
                body={"daily_revenue_target": 6666, "merchant_city": "深圳"},
                merchant=a_merchant,
                db=s,
                _role=None,
            )
            assert resp["code"] == 0

        async with sf() as s:
            prefs = (await s.get(Merchant, MID)).preferences
        assert prefs["zones"] == ZONES                        # B 的改动
        assert prefs["zone_assignments"] == ASSIGNMENTS
        assert prefs["daily_revenue_target"] == 6666.0        # A 的改动
        assert prefs["merchant_city"] == "深圳"
        assert prefs["cert_expiry_reminder_days"] == 30


class TestSinglePutRoundtrip:
    """单次 PUT 全字段往返不变、旧 preferences 兼容（HTTP 层，顺序请求）。"""

    async def test_full_field_roundtrip(self, client):
        headers = _headers()
        body = {
            "voice_dialect": "cantonese",
            "business_hours": "night",
            "notification_enabled": False,
            "push_enabled": False,
            "risk_profile": "aggressive",
            "merchant_city": "杭州",
            "daily_revenue_target": 800,
            "zones": ZONES,
            "zone_assignments": ASSIGNMENTS,
        }
        res = await client.put("/api/v1/auth/me/preferences", json=body, headers=headers)
        assert res.status_code == 200
        assert res.json()["data"]["daily_revenue_target"] == 800
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        d = got.json()["data"]
        assert d["voice_dialect"] == "cantonese"
        assert d["business_hours"] == "night"
        assert d["push_enabled"] is False
        assert d["notification_enabled"] is False
        assert d["risk_profile"] == "aggressive"
        assert d["merchant_city"] == "杭州"
        assert d["daily_revenue_target"] == 800
        assert d["zones"] == ZONES
        assert d["zone_assignments"] == ASSIGNMENTS

    async def test_legacy_unknown_keys_preserved(self, client, db_session):
        """库里已有旧偏好（含未知历史键 + zones），PUT 单字段后全部保留。"""
        legacy = {
            "voice_dialect": "cantonese",
            "notification_enabled": False,   # 旧键，无 push_enabled
            "merchant_city": "广州",
            "cert_expiry_reminder_days": 30,  # 额外键
            "zones": [{"id": "old", "name": "老区"}],
            "zone_assignments": {"1": "old"},
        }
        async with db_session() as s:
            await _force_prefs(s, legacy)

        headers = {"X-Test-Merchant-Id": str(MID)}
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"daily_revenue_target": 500},
            headers=headers,
        )
        assert res.status_code == 200
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        d = got.json()["data"]
        assert d["voice_dialect"] == "cantonese"
        assert d["merchant_city"] == "广州"
        assert d["daily_revenue_target"] == 500
        assert d["push_enabled"] is False           # 旧 notification_enabled 别名
        assert d["notification_enabled"] is False
        assert d["zones"] == [{"id": "old", "name": "老区"}]
        assert d["zone_assignments"] == {"1": "old"}
        # 未知额外键不在 GET 固定字段中，但必须仍留在库里
        async with db_session() as s:
            prefs = (await s.get(Merchant, MID)).preferences
        assert prefs["cert_expiry_reminder_days"] == 30


class TestZoneValidationNoRegression:
    """R2 契约：zones / zone_assignments 非法值仍 422，且不落库。"""

    @pytest.mark.parametrize(
        "bad_zones",
        [
            "not-a-list",
            [{"id": "a", "name": "A区"}, {"id": "a", "name": "B区"}],
            [{"id": "a", "name": "   "}],
            [{"id": "bad id!", "name": "A区"}],
        ],
    )
    async def test_invalid_zones_422(self, client, bad_zones):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": bad_zones},
            headers=headers,
        )
        assert res.status_code == 422
        got = await client.get("/api/v1/auth/me/preferences", headers=headers)
        assert got.json()["data"]["zones"] == []

    async def test_dangling_assignment_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": {"1": "ghost"}},
            headers=headers,
        )
        assert res.status_code == 422

    async def test_assignments_not_dict_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": ["veg"]},
            headers=headers,
        )
        assert res.status_code == 422

    async def test_assignment_without_zone_422(self, client):
        headers = _headers()
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"zone_assignments": {"1": "veg"}},
            headers=headers,
        )
        assert res.status_code == 422


class TestTenantIsolation:
    """租户隔离：行锁按认证商户 id，A 的 PUT 不影响 B。"""

    async def test_put_a_does_not_touch_b(self, client):
        a, b = _headers(), _headers()
        await client.put(
            "/api/v1/auth/me/preferences",
            json={"zones": ZONES, "zone_assignments": ASSIGNMENTS, "merchant_city": "北京"},
            headers=a,
        )
        got = await client.get("/api/v1/auth/me/preferences", headers=b)
        d = got.json()["data"]
        assert d["zones"] == []
        assert d["zone_assignments"] == {}
        assert d["merchant_city"] == "上海"

    async def test_forged_merchant_id_in_body_ignored(self, client):
        """请求体伪造 merchant_id / tenant_id：只写认证商户，不越权。"""
        a = _headers()
        b = str(uuid.uuid4())
        res = await client.put(
            "/api/v1/auth/me/preferences",
            json={"merchant_id": b, "tenant_id": b, "voice_dialect": "cantonese"},
            headers=a,
        )
        assert res.status_code == 200
        got_a = await client.get("/api/v1/auth/me/preferences", headers=a)
        assert got_a.json()["data"]["voice_dialect"] == "cantonese"
        got_b = await client.get(
            "/api/v1/auth/me/preferences",
            headers={"X-Test-Merchant-Id": b},
        )
        assert got_b.json()["data"]["voice_dialect"] == "mandarin"
