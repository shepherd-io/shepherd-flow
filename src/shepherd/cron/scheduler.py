"""Cron scheduler — periodic job execution within the Gateway process.

Uses croniter for cron expression parsing. Runs system-level jobs
(curator, backup, cleanup) and user-defined cron jobs.

Lifecycle:
- active → running → active (normal cycle)
- suspended → auto-paused job
- disabled → manually disabled
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import croniter

logger = logging.getLogger("shepherd.cron")

# Default check interval: 60 seconds
DEFAULT_CHECK_INTERVAL = 60

# Database path for cron tables (now in runtime.db)
RUNTIME_DB_PATH = os.path.expanduser("~/.shepherd/data/runtime.db")

def _get_db_path() -> str:
    return os.path.expanduser(
        os.environ.get("SHEPHERD_RUNTIME_DB_PATH", RUNTIME_DB_PATH)
    )


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_get_db_path())
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


# ── Cron scheduler ────────────────────────────────────────────

class CronScheduler:
    """Periodic job scheduler using cron expressions."""

    def __init__(self, check_interval: int = DEFAULT_CHECK_INTERVAL):
        self.check_interval = check_interval

    async def run(self) -> None:
        """Main scheduler loop."""
        logger.info("Cron scheduler started (check=%ds)", self.check_interval)

        # Seed system jobs on first run
        self._seed_system_jobs()

        while True:
            try:
                await self._execute_due_jobs()
            except Exception:
                logger.exception("Cron scheduler error")
            await asyncio.sleep(self.check_interval)

    # ── seed system jobs ──────────────────────────────────────

    def _seed_system_jobs(self) -> None:
        """Ensure system-level cron jobs exist in the database."""
        system_jobs = [
            {
                "id": "sys-curator",
                "name": "Curator周期整理",
                "schedule": "0 3 * * 0",  # Sundays at 3 AM
                "job_type": "curator",
            },
            {
                "id": "sys-backup",
                "name": "数据库备份",
                "schedule": "0 2 * * *",  # Daily at 2 AM
                "job_type": "backup",
            },
            {
                "id": "sys-cleanup",
                "name": "会话清理",
                "schedule": "0 4 * * *",  # Daily at 4 AM
                "job_type": "cleanup",
            },
        ]

        now = datetime.now()
        with _connect() as conn:
            for job in system_jobs:
                existing = conn.execute(
                    "SELECT id FROM cron_jobs WHERE id = ?", (job["id"],)
                ).fetchone()
                if existing is None:
                    # Compute next run time
                    cron = croniter.croniter(job["schedule"], now)
                    next_run = cron.get_next(datetime).strftime("%Y-%m-%d %H:%M:%S")

                    conn.execute(
                        """INSERT INTO cron_jobs (id, name, schedule, job_type, status, next_run_at)
                           VALUES (?, ?, ?, ?, 'active', ?)""",
                        (job["id"], job["name"], job["schedule"], job["job_type"], next_run),
                    )
            conn.commit()

    # ── execution ──────────────────────────────────────────────

    async def _execute_due_jobs(self) -> None:
        """Find and execute jobs whose next_run_at has passed."""
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")

        with _connect() as conn:
            due = conn.execute(
                """SELECT * FROM cron_jobs
                   WHERE status = 'active' AND next_run_at <= ?""",
                (now_str,),
            ).fetchall()

        for row in due:
            job = dict(row)
            asyncio.create_task(self._execute_job(job, now))

    async def _execute_job(self, job: dict, now: datetime) -> None:
        """Execute a single cron job and update its state."""
        job_id = job["id"]
        started_at = int(time.time() * 1000)

        try:
            # Mark running
            with _connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET status = 'running', last_run_at = ? WHERE id = ?",
                    (now.strftime("%Y-%m-%d %H:%M:%S"), job_id),
                )
                conn.commit()

            # Execute based on type
            result = await self._run_job_type(job)

            # Compute next run
            cron = croniter.croniter(job["schedule"], now)
            next_run = cron.get_next(datetime).strftime("%Y-%m-%d %H:%M:%S")

            duration_ms = int(time.time() * 1000) - started_at

            # Log run
            with _connect() as conn:
                conn.execute(
                    "INSERT INTO cron_run_log (job_id, status, completed_at, duration_ms, output) VALUES (?, ?, ?, ?, ?)",
                    (job_id, result.get("status", "ok"), datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     duration_ms, str(result)),
                )

                # Update job: status back to active, next run, last result
                run_count = (job.get("run_count", 0) or 0) + 1
                max_runs = job.get("max_runs")

                if max_runs is not None and run_count >= max_runs:
                    new_status = "disabled"
                else:
                    new_status = "active"

                conn.execute(
                    """UPDATE cron_jobs
                       SET status = ?, next_run_at = ?, last_result = ?, run_count = ?, updated_at = ?
                       WHERE id = ?""",
                    (new_status, next_run, result.get("status", "ok"), run_count,
                     datetime.now().strftime("%Y-%m-%d %H:%M:%S"), job_id),
                )
                conn.commit()

            logger.info("Cron job %s completed: %s (next: %s)", job_id, result.get("status"), next_run)

        except Exception as exc:
            duration_ms = int(time.time() * 1000) - started_at
            tb = traceback.format_exc()
            logger.exception("Cron job %s failed", job_id)

            with _connect() as conn:
                conn.execute(
                    "INSERT INTO cron_run_log (job_id, status, completed_at, duration_ms, error) VALUES (?, ?, ?, ?, ?)",
                    (job_id, "error", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), duration_ms, str(exc)[:500]),
                )
                conn.execute(
                    "UPDATE cron_jobs SET status = 'active', last_result = 'error', updated_at = ? WHERE id = ?",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), job_id),
                )
                conn.commit()

    async def _run_job_type(self, job: dict) -> dict[str, str]:
        """Execute the specific job type."""
        job_type = job["job_type"]

        if job_type == "curator":
            return await self._run_curator(job)
        elif job_type == "backup":
            return await self._run_backup()
        elif job_type == "cleanup":
            return await self._run_cleanup()
        elif job_type == "agent":
            # User-defined agent job — would spawn an agent process
            return {"status": "ok", "note": "Agent job (not yet implemented)"}
        else:
            return {"status": "error", "reason": f"Unknown job type: {job_type}"}

    async def _run_curator(self, job: dict) -> dict[str, str]:
        """Run the skill curator — maintenance cycle for skills."""
        try:
            # Placeholder: would invoke curator logic
            logger.info("Curator job: maintenance cycle started")
            return {"status": "ok", "action": "curator_cycle"}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    async def _run_backup(self) -> dict[str, str]:
        """Backup memory.db to backups/ directory."""
        try:
            db_path = os.path.expanduser(_get_db_path())
            if not os.path.isfile(db_path):
                return {"status": "skipped", "reason": "DB not found"}

            backup_dir = os.path.join(os.path.dirname(db_path), "backups")
            os.makedirs(backup_dir, exist_ok=True)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(backup_dir, f"shepherd_{timestamp}.db")

            # Use sqlite3 backup API
            src = sqlite3.connect(db_path)
            dst = sqlite3.connect(backup_path)
            src.backup(dst)
            src.close()
            dst.close()

            # Cleanup old backups (keep last 7)
            backups = sorted(Path(backup_dir).glob("shepherd_*.db"))
            for old in backups[:-7]:
                old.unlink()

            logger.info("Backup: %s", backup_path)
            return {"status": "ok", "path": backup_path}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    async def _run_cleanup(self) -> dict[str, str]:
        """Cleanup expired sessions (30+ days)."""
        try:
            with _connect() as conn:
                result = conn.execute(
                    """DELETE FROM sessions
                       WHERE ended_at IS NOT NULL
                       AND ended_at < datetime('now', '-30 days', 'localtime')"""
                )
                deleted = result.rowcount
                conn.commit()
            logger.info("Cleanup: removed %d old sessions", deleted)
            return {"status": "ok", "deleted_sessions": deleted}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    # ── Profile lifecycle hooks ───────────────────────────────

    def on_profile_suspended(self, profile_id: str) -> None:
        """Pause cron jobs for a suspended profile."""
        with _connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'paused' WHERE profile = ? AND status = 'active'",
                (profile_id,),
            )
            conn.commit()

    def on_profile_archived(self, profile_id: str) -> None:
        """Disable cron jobs for an archived profile."""
        with _connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'disabled' WHERE profile = ?",
                (profile_id,),
            )
            conn.commit()

    def on_profile_activated(self, profile_id: str) -> None:
        """Re-enable cron jobs for a reactivated profile."""
        with _connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'active' WHERE profile = ? AND status IN ('paused', 'disabled')",
                (profile_id,),
            )
            conn.commit()
