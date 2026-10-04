"""共享日结守卫测试 —— P2-3：日结锁 TOCTOU 竞态修复。

修复内容（完整设计见 app/services/settlement_guard.py 模块头注释）：
  - 业务写入守卫（pos/voice/inventory）与日结 close 收敛到同一把
    「商户行 FOR UPDATE 锁」串行化：close 在算快照之前先锁商户行，业务
    守卫在锁内检查 closed 状态，堵住「快照算完 → close 提交之前」并发
    流水入账被日结漏记的 check-then-act 窗口；
  - voice 的 confirm/void/edit 把守卫调用挪到 ``with_for_update()`` 查
    VoiceLog 之前，恢复全库锁序 Merchant → VoiceLog → InventoryRecord
    → 批次（id 升序），消除 Merchant 锁在 VoiceLog 之后获取的 ABBA 违序。

SQLite 测试库说明：SQLite 方言静默忽略 FOR UPDATE（不报错、不加锁），
因此本文件只验证守卫的行为语义（放行 / 409 文案 / 跨商户隔离 / 调用
顺序先于 VoiceLog 锁）。并发正确性由上述锁序设计保证——生产 PG 上
商户行锁真实生效：close 持锁期间业务守卫阻塞在锁队列，close 提交后
读到 closed 被 409 拦截；业务先持锁则 close 的快照计算等到其提交后
才开始，快照必含该笔。单测环境无法也不应模拟真并发行锁竞争。
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from fastapi import HTTPException
from tests.conftest import TEST_MERCHANT_ID

from app.core.timezone import cst_today
from app.models.merchant import Merchant
from app.models.pos import DailySettlement
from app.services.settlement_guard import (
    ensure_settlement_open,
    lock_merchant_row,
)


OTHER_MERCHANT_ID = "00000000-0000-0000-0000-0000000000ee"


async def _seed_closed_settlement(db_session, merchant_id, *, day=None, status="closed"):
    """直接落一行日结（默认 closed），绕过 close 端点以聚焦守卫本身。"""
    async with db_session() as session:
        session.add(
            DailySettlement(
                merchant_id=uuid.UUID(merchant_id) if isinstance(merchant_id, str) else merchant_id,
                date=day or cst_today(),
                status=status,
            )
        )
        await session.commit()


# ═══════════════════════════════════════════════════════════════════
# 共享守卫 ensure_settlement_open 的三种表现
# ═══════════════════════════════════════════════════════════════════


class TestEnsureSettlementOpen:
    async def test_passes_when_no_settlement_row(self, db_session):
        """表现一：当日没有日结行（尚未日结）→ 放行，不抛异常。"""
        async with db_session() as session:
            # 无任何 DailySettlement 行；守卫先锁商户行（恒存在）再查，
            # 不存在 settlement 行时不得误伤。
            await ensure_settlement_open(session, uuid.UUID(TEST_MERCHANT_ID))

    async def test_passes_when_settlement_open(self, db_session):
        """表现一（变体）：行存在但 status=open（reopen 补录中）→ 放行。"""
        await _seed_closed_settlement(db_session, TEST_MERCHANT_ID, status="open")
        async with db_session() as session:
            await ensure_settlement_open(session, uuid.UUID(TEST_MERCHANT_ID))

    async def test_raises_409_when_closed(self, db_session):
        """表现二：当日已 closed → 409，文案与既有拦截一致（含日期）。"""
        today = cst_today()
        await _seed_closed_settlement(db_session, TEST_MERCHANT_ID, day=today)
        async with db_session() as session:
            with pytest.raises(HTTPException) as exc_info:
                await ensure_settlement_open(session, uuid.UUID(TEST_MERCHANT_ID))
        assert exc_info.value.status_code == 409
        assert "日结已关闭" in exc_info.value.detail
        assert today.isoformat() in exc_info.value.detail
        assert "重新日结" in exc_info.value.detail

    async def test_action_date_targets_business_day(self, db_session):
        """action_date 参数：守卫按目标业务日判定，而非恒按今天。

        离线补账/撤销历史流水的调用方传入流水的所属业务日：
        命中该日 closed → 409；今天未日结 → 放行。
        """
        yesterday = cst_today() - timedelta(days=1)
        await _seed_closed_settlement(db_session, TEST_MERCHANT_ID, day=yesterday)
        async with db_session() as session:
            with pytest.raises(HTTPException) as exc_info:
                await ensure_settlement_open(
                    session, uuid.UUID(TEST_MERCHANT_ID), action_date=yesterday
                )
            assert exc_info.value.status_code == 409
            assert yesterday.isoformat() in exc_info.value.detail
            # 今天没有 closed 行 → 放行
            await ensure_settlement_open(
                session, uuid.UUID(TEST_MERCHANT_ID), action_date=cst_today()
            )

    async def test_cross_merchant_not_affected(self, db_session):
        """表现三：跨商户互不影响 —— A 商户已 closed 不拦 B 商户。

        守卫锁的是各自商户的 Merchant 行（每商户一个串行化点），
        日结检查也按 merchant_id 过滤，A 的日结状态对 B 不可见。
        """
        async with db_session() as session:
            session.add(Merchant(id=uuid.UUID(OTHER_MERCHANT_ID), name="隔壁摊位"))
            await session.commit()
        await _seed_closed_settlement(db_session, TEST_MERCHANT_ID)
        async with db_session() as session:
            await ensure_settlement_open(session, uuid.UUID(OTHER_MERCHANT_ID))

    async def test_missing_merchant_row_raises_404(self, db_session):
        """防御路径：商户行不存在（无行可锁，串行化失效）→ 显式 404。"""
        async with db_session() as session:
            with pytest.raises(HTTPException) as exc_info:
                await ensure_settlement_open(session, uuid.uuid4())
        assert exc_info.value.status_code == 404
        assert "商户不存在" in exc_info.value.detail

    async def test_lock_merchant_row_returns_merchant(self, db_session):
        """lock_merchant_row：日结 close 侧的串行化入口，返回加锁的商户行。"""
        async with db_session() as session:
            merchant = await lock_merchant_row(session, uuid.UUID(TEST_MERCHANT_ID))
        assert merchant is not None
        assert merchant.id == uuid.UUID(TEST_MERCHANT_ID)


# ═══════════════════════════════════════════════════════════════════
# 回归：voice confirm 在日结 closed 后仍被 409 拦截（P2-3 改动路径）
# ═══════════════════════════════════════════════════════════════════


class TestVoiceConfirmSettlementRegression:
    async def test_confirm_blocked_after_settlement_closed(self, client):
        """日结 closed 后 confirm 语音单 → 409（守卫语义回归）。

        P2-3 把守卫从「锁 VoiceLog 之后」挪到「锁 VoiceLog 之前」，
        拦截语义必须保持：closed 日不得再确认语音单入账。
        """
        parse_resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜50斤，三毛钱一斤"},
        )
        assert parse_resp.status_code == 200
        voice_log_id = parse_resp.json()["data"]["parsed"]["voice_log_id"]

        closed = await client.post(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close")
        assert closed.status_code == 200

        confirm_resp = await client.post(
            "/api/v1/voice/confirm", json={"voice_log_id": voice_log_id}
        )
        assert confirm_resp.status_code == 409
        assert "日结已关闭" in confirm_resp.json()["detail"]
        # 该单仍停在 parsed（未被入账），reopen 后可继续确认
        assert confirm_resp.json()["detail"].split("(")[1].startswith(cst_today().isoformat())

    async def test_guard_runs_before_voice_log_lock(self, client):
        """锁序回归：守卫必须先于 VoiceLog 查询执行。

        P2-3 的调用顺序调整（confirm 在 ``with_for_update()`` 查 VoiceLog
        之前先调 ensure_settlement_open）在 SQLite 上唯一可观测的行为差异：
        日结 closed 时，对一个不存在的 voice_log_id 请求 confirm，
        得到的是 409（日结拦截）而不是 404（Voice log not found）——
        证明商户行锁的获取先于 VoiceLog 锁，全库锁序
        Merchant → VoiceLog → InventoryRecord → 批次 保持成立。
        """
        closed = await client.post(f"/api/v1/pos/daily-settlement/{cst_today().isoformat()}/close")
        assert closed.status_code == 200

        confirm_resp = await client.post(
            "/api/v1/voice/confirm",
            json={"voice_log_id": str(uuid.uuid4())},
        )
        assert confirm_resp.status_code == 409
        assert "日结已关闭" in confirm_resp.json()["detail"]

    async def test_confirm_allowed_again_after_reopen(self, client):
        """闭环：reopen 解锁后 confirm 放行（守卫不改变 reopen 语义）。"""
        parse_resp = await client.post(
            "/api/v1/voice/parse-text",
            json={"merchant_id": TEST_MERCHANT_ID, "text": "进了白菜20斤"},
        )
        voice_log_id = parse_resp.json()["data"]["parsed"]["voice_log_id"]

        today = cst_today().isoformat()
        assert (await client.post(f"/api/v1/pos/daily-settlement/{today}/close")).status_code == 200
        blocked = await client.post("/api/v1/voice/confirm", json={"voice_log_id": voice_log_id})
        assert blocked.status_code == 409

        reopened = await client.post(f"/api/v1/pos/daily-settlement/{today}/reopen")
        assert reopened.status_code == 200

        confirm_resp = await client.post(
            "/api/v1/voice/confirm", json={"voice_log_id": voice_log_id}
        )
        assert confirm_resp.status_code == 200
        assert confirm_resp.json()["code"] == 0
