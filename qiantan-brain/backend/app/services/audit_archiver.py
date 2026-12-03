"""Audit log archiving service — periodically archives old audit logs to compressed files."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.timezone import utc_now
from app.models.admin_audit import AdminAuditLog


logger = logging.getLogger(__name__)

_sqlite_archive_lock = asyncio.Lock()


async def _archive_batches(
    db: AsyncSession,
    *,
    batch_size: int,
    max_rows: int,
    is_postgres: bool,
) -> dict:
    cutoff = utc_now() - timedelta(days=settings.audit_archive_days)
    archive_dir = Path(settings.audit_archive_dir)

    total_archived = 0
    batch_idx = 0
    created_files: list[str] = []

    while total_archived < max_rows:
        chunk_limit = min(batch_size, max_rows - total_archived)
        stmt = (
            select(AdminAuditLog)
            .where(AdminAuditLog.created_at < cutoff)
            .order_by(AdminAuditLog.created_at.asc(), AdminAuditLog.id.asc())
            .limit(chunk_limit)
        )
        if is_postgres:
            stmt = stmt.with_for_update(skip_locked=True)

        records = (await db.execute(stmt)).scalars().all()
        if not records:
            break

        archive_dir.mkdir(parents=True, exist_ok=True)
        # 文件名含微秒与批序号：避免同秒/同批归档互相覆盖导致审计数据丢失
        archive_file = (
            archive_dir / f"audit-{utc_now().strftime('%Y%m%d-%H%M%S%f')}-{batch_idx:04d}.jsonl.gz"
        )
        tmp_file = archive_file.with_name(archive_file.name + ".tmp")

        try:
            with gzip.open(tmp_file, "wt", encoding="utf-8") as f:
                for r in records:
                    f.write(
                        json.dumps(
                            {
                                "id": str(r.id),
                                "admin_id": r.admin_id,
                                "admin_email": r.admin_email,
                                "action": r.action,
                                "resource_type": r.resource_type,
                                "resource_id": r.resource_id,
                                "detail": r.detail,
                                "ip_address": r.ip_address,
                                "created_at": r.created_at.isoformat() if r.created_at else None,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )

            archived_ids = [r.id for r in records]
            del_res = cast(
                CursorResult[Any],
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.id.in_(archived_ids))),
            )
            if not del_res.rowcount:
                await db.rollback()
                tmp_file.unlink(missing_ok=True)
                logger.error("Audit archive delete affected 0 rows; aborting loop to avoid spin")
                break
            await db.commit()
            tmp_file.replace(archive_file)
        except Exception:
            await db.rollback()
            tmp_file.unlink(missing_ok=True)
            raise

        total_archived += len(records)
        batch_idx += 1
        created_files.append(str(archive_file))
        logger.info("Archived %d audit logs to %s", len(records), archive_file)

    if total_archived == 0:
        return {"archived": 0, "message": "No logs to archive"}

    return {
        "archived": total_archived,
        "file": created_files[0],
        "files": created_files,
        "batches": len(created_files),
        "capped": total_archived >= max_rows,
    }


async def archive_old_audit_logs(
    db: AsyncSession,
    *,
    batch_size: int | None = None,
    max_rows: int | None = None,
) -> dict:
    """Archive audit logs older than audit_archive_days to compressed JSONL files.

    Deletes archived records after successful write.
    Returns a status dict with count and file path.
    """
    if not settings.audit_archive_enabled:
        return {"archived": 0, "message": "Audit archiving is disabled"}

    eff_batch_size = max(
        1, batch_size if batch_size is not None else settings.audit_archive_batch_size
    )
    eff_max_rows = max(1, max_rows if max_rows is not None else settings.audit_archive_max_rows)

    bind = db.get_bind()
    is_postgres = bind is not None and bind.dialect.name == "postgresql"

    if is_postgres:
        return await _archive_batches(
            db, batch_size=eff_batch_size, max_rows=eff_max_rows, is_postgres=True
        )

    async with _sqlite_archive_lock:
        return await _archive_batches(
            db, batch_size=eff_batch_size, max_rows=eff_max_rows, is_postgres=False
        )
