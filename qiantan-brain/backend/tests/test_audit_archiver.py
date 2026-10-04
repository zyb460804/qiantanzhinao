"""审计日志归档服务测试 — app/services/audit_archiver.archive_old_audit_logs。

合规敏感路径，覆盖清单：
1. 归档窗口：created_at 早于 audit_archive_days（默认 90 天）的行才归档，
   窗口内新日志不动（cutoff 两侧各取样）
2. 归档后原表行处理：到期行从 admin_audit_logs 删除，窗口内行原样保留
3. 归档行完整性：gzip JSONL 逐行 JSON 字段与种子完全一致
   （id 转 str、created_at 转 ISO、全部业务字段无损）
4. 返回契约：{"archived": N, "file": 路径}；文件位于 archives/audit/ 且 .jsonl.gz 结尾
5. 幂等：归档后再跑 → {"archived": 0, "message": ...}，不产生新归档文件
6. 空表：无到期日志 → archived=0
"""

from __future__ import annotations

import gzip
import json
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.core.timezone import utc_now
from app.models.admin_audit import AdminAuditLog
from app.services.audit_archiver import archive_old_audit_logs


def _make_log(*, age_days, action="update", **overrides):
    """构造一条审计日志；created_at 按年龄偏移（naive UTC，与 DB 列一致）。"""
    return AdminAuditLog(
        id=uuid.uuid4(),
        admin_id=overrides.get("admin_id", "admin-001"),
        admin_email=overrides.get("admin_email", "ops@example.com"),
        action=action,
        resource_type=overrides.get("resource_type", "tenant"),
        resource_id=overrides.get("resource_id", "res-001"),
        detail=overrides.get("detail", '{"before": 1, "after": 2}'),
        ip_address=overrides.get("ip_address", "203.0.113.10"),
        user_agent=overrides.get("user_agent", "pytest"),
        created_at=utc_now() - timedelta(days=age_days),
    )


class TestArchiveOldAuditLogs:
    async def test_archives_expired_rows_and_keeps_recent_ones(
        self, db_session, monkeypatch, tmp_path
    ):
        """到期 3 行归档删除；窗口内 2 行保留在原表。"""
        monkeypatch.chdir(tmp_path)  # 归档文件写入 tmp，不污染仓库

        old_logs = [_make_log(age_days=100 + i, action="login") for i in range(3)]
        recent_logs = [_make_log(age_days=1, action="create") for _ in range(2)]
        async with db_session() as session:
            session.add_all(old_logs + recent_logs)
            await session.commit()

        async with db_session() as session:
            result = await archive_old_audit_logs(session)

        assert result["archived"] == 3
        # 服务返回相对路径 archives/audit/...（相对当前 cwd=tmp_path）
        archive_file = Path(result["file"])
        assert archive_file.name.endswith(".jsonl.gz")
        assert archive_file.resolve().parent == (tmp_path / "archives" / "audit").resolve()
        assert archive_file.exists()

        # 原表行处理：旧 3 行已删、新 2 行保留
        async with db_session() as session:
            remaining = (await session.execute(select(AdminAuditLog))).scalars().all()
        assert len(remaining) == 2
        assert {log.id for log in remaining} == {log.id for log in recent_logs}

    async def test_archived_jsonl_rows_are_complete_and_faithful(
        self, db_session, monkeypatch, tmp_path
    ):
        """归档行完整性：逐字段与种子一致，字段集合恰好为审计列的 JSON 投影。"""
        monkeypatch.chdir(tmp_path)

        target = _make_log(
            age_days=95,
            action="delete",
            admin_id="admin-神秘管理员",
            admin_email="auditor@example.com",
            resource_type="subscription",
            resource_id="sub-42",
            detail='{"note": "合规导出校验，含中文与符号 ·<>"}',
            ip_address="198.51.100.7",
        )
        async with db_session() as session:
            session.add(target)
            await session.commit()
            expected_created_at = target.created_at.isoformat()
            expected_id = str(target.id)

            result = await archive_old_audit_logs(session)

        assert result["archived"] == 1
        with gzip.open(Path(result["file"]), "rt", encoding="utf-8") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        assert len(lines) == 1

        row = json.loads(lines[0])
        assert set(row.keys()) == {
            "id",
            "admin_id",
            "admin_email",
            "action",
            "resource_type",
            "resource_id",
            "detail",
            "ip_address",
            "created_at",
        }
        assert row["id"] == expected_id  # UUID 转字符串
        assert row["admin_id"] == "admin-神秘管理员"
        assert row["admin_email"] == "auditor@example.com"
        assert row["action"] == "delete"
        assert row["resource_type"] == "subscription"
        assert row["resource_id"] == "sub-42"
        assert row["detail"] == '{"note": "合规导出校验，含中文与符号 ·<>"}'
        assert row["ip_address"] == "198.51.100.7"
        assert row["created_at"] == expected_created_at  # ISO 字符串无损

    async def test_cutoff_boundary_only_archives_rows_older_than_window(
        self, db_session, monkeypatch, tmp_path
    ):
        """窗口边界：91 天前（到期）归档、89 天前（未到期）保留。"""
        monkeypatch.chdir(tmp_path)

        expired = _make_log(age_days=91, action="logout")
        within = _make_log(age_days=89, action="login")
        async with db_session() as session:
            session.add_all([expired, within])
            await session.commit()

        async with db_session() as session:
            result = await archive_old_audit_logs(session)

        assert result["archived"] == 1
        async with db_session() as session:
            remaining = (await session.execute(select(AdminAuditLog))).scalars().all()
        assert [log.id for log in remaining] == [within.id]

    async def test_second_run_is_idempotent(self, db_session, monkeypatch, tmp_path):
        """幂等：首次归档后再次运行 → archived=0、不新增归档文件、表已空。"""
        monkeypatch.chdir(tmp_path)

        async with db_session() as session:
            session.add(_make_log(age_days=120, action="login"))
            await session.commit()

        async with db_session() as session:
            first = await archive_old_audit_logs(session)
        assert first["archived"] == 1
        archive_dir = tmp_path / "archives" / "audit"
        files_after_first = set(archive_dir.glob("*.jsonl.gz"))
        assert len(files_after_first) == 1

        async with db_session() as session:
            second = await archive_old_audit_logs(session)

        assert second == {"archived": 0, "message": "No logs to archive"}
        assert set(archive_dir.glob("*.jsonl.gz")) == files_after_first  # 无新文件

        async with db_session() as session:
            leftover = (await session.execute(select(AdminAuditLog))).scalars().all()
        assert leftover == []

    async def test_empty_table_returns_zero_without_creating_file(
        self, db_session, monkeypatch, tmp_path
    ):
        """空表：archived=0，且不创建任何归档目录/文件。"""
        monkeypatch.chdir(tmp_path)

        async with db_session() as session:
            result = await archive_old_audit_logs(session)

        assert result == {"archived": 0, "message": "No logs to archive"}
        assert not (tmp_path / "archives").exists()

    async def test_respects_configured_archive_days(self, db_session, monkeypatch, tmp_path):
        """audit_archive_days 配置生效：改为 7 天后，30 天前的日志也会被归档。"""
        from app.config import settings

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "audit_archive_days", 7)

        log_30d = _make_log(age_days=30, action="login")
        log_3d = _make_log(age_days=3, action="login")
        async with db_session() as session:
            session.add_all([log_30d, log_3d])
            await session.commit()

        async with db_session() as session:
            result = await archive_old_audit_logs(session)

        assert result["archived"] == 1
        async with db_session() as session:
            remaining = (await session.execute(select(AdminAuditLog))).scalars().all()
        assert [log.id for log in remaining] == [log_3d.id]
