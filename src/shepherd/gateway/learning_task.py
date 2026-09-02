"""Learning background task — periodic Curator + SkillAutoCreator.

Runs every LEARNING_INTERVAL_HOURS (default 6).  On each tick:
  0. Check sessions table for new sessions since last review
  1. CuratorReflector.reflect() → analyze sessions + skills
  2. SkillAutoCreator.scan() → detect repeated patterns
  3. Send bilingual summary to Feishu via adapter (only if substantive)

This is the "💡 学习复盘 · Learning Review" that users see.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from typing import Optional

logger = logging.getLogger(__name__)

LEARNING_INTERVAL_HOURS = 6  # 每 6 小时复盘一次 · Review every 6 hours
RUNTIME_DB_PATH = os.path.expanduser(
    os.environ.get("SHEPHERD_RUNTIME_DB_PATH", "~/.shepherd/data/runtime.db")
)


async def run_learning_loop(
    adapter,
    chat_id: str,
    *,
    backend=None,
    skills_dir: str = "",
    profile_id: str = "",
    interval_hours: int = LEARNING_INTERVAL_HOURS,
) -> None:
    """Background coroutine — never returns. Runs curator + skill creator periodically.

    Args:
        adapter: PlatformAdapter for sending results to Feishu.
        chat_id: Feishu chat to send results to.
        backend: MemoryBackend instance.
        skills_dir: Path to skills directory.
        profile_id: Agent profile name.
        interval_hours: How often to run (default 6h).
    """
    if backend is None:
        logger.warning("Learning loop: no backend, skipping")
        return
    if not skills_dir:
        logger.warning("Learning loop: no skills_dir, skipping")
        return

    interval = interval_hours * 3600
    logger.info(
        "Learning loop started — interval=%dh profile=%s", interval_hours, profile_id
    )

    while True:
        try:
            await asyncio.sleep(interval)

            # ── Step 0: New session detection ─────────
            new_session_count = _count_new_sessions()
            if new_session_count == 0:
                logger.info("Learning loop: no new sessions, skipping")
                continue  # skip this cycle entirely

            # ── Step 1: Curator Reflection ────────────
            curator_report = None
            try:
                from shepherd.learning.curator_reflector import CuratorReflector
                curator = CuratorReflector(
                    backend=backend,
                    skills_dir=skills_dir,
                    profile_id=profile_id,
                    runtime_db_path=RUNTIME_DB_PATH,
                )
                curator_report = await curator.reflect()
            except Exception as exc:
                logger.warning("CuratorReflector failed: %s", exc)

            # ── Step 2: Skill Auto-Creator ─────────────
            skill_candidates = []
            try:
                # SkillAutoCreator requires a TrajectoryStore (get_recent interface).
                # If backend supports it, scan for patterns. Otherwise skip silently.
                if hasattr(backend, 'get_recent') and callable(getattr(backend, 'get_recent')):
                    from shepherd.learning.skill_autocreator import SkillAutoCreator
                    creator = SkillAutoCreator(
                        trajectory_db=backend,
                        output_dir=skills_dir,
                    )
                    skill_candidates = await creator.scan()
            except Exception as exc:
                logger.debug("SkillAutoCreator not available (backend lacks get_recent): %s", exc)

            # ── Step 3: Build bilingual summary (guard: only if substantive) ────────
            parts: list[str] = []

            if curator_report:
                sp = curator_report.session_patterns
                if sp and sp.total_sessions > 0:
                    parts.append(
                        f"📊 会话 {sp.total_sessions} 次, "
                        f"平均 {sp.avg_turns:.1f} 轮/次 · "
                        f"Sessions {sp.total_sessions}, "
                        f"avg {sp.avg_turns:.1f} turns"
                    )
                if curator_report.skill_evaluations:
                    skills_ok = sum(
                        1 for s in curator_report.skill_evaluations
                        if s.recommendation == "keep"
                    )
                    skills_warn = sum(
                        1 for s in curator_report.skill_evaluations
                        if s.recommendation != "keep"
                    )
                    parts.append(
                        f"🛠️ 技能 {skills_ok} 正常, "
                        f"{skills_warn} 需关注 · "
                        f"Skills {skills_ok} OK, {skills_warn} need attention"
                    )
                if curator_report.contradictions_detected > 0:
                    parts.append(
                        f"🔄 记忆矛盾 {curator_report.contradictions_detected} 处 · "
                        f"Contradictions {curator_report.contradictions_detected}"
                    )
                if curator_report.stale_items > 0:
                    parts.append(
                        f"📦 标记过时 {curator_report.stale_items} 条 · "
                        f"Stale {curator_report.stale_items} items"
                    )
                for suggestion in curator_report.suggestions[:3]:
                    parts.append(f"💡 {suggestion}")

            if skill_candidates:
                parts.append(
                    f"🔧 发现 {len(skill_candidates)} 个可创建技能 · "
                    f"Found {len(skill_candidates)} skill candidates"
                )
                for c in skill_candidates[:3]:  # show top 3
                    parts.append(f"  • {c.name} (出现 {c.session_count} 次 · {c.session_count} uses)")

            # Only send if there's substantive output
            if parts:
                title = "💡 学习复盘 · Learning Review\n"
                summary = title + "\n".join(parts)

                # ── Step 4: Send to Feishu ─────────────────
                try:
                    await adapter.send_message(chat_id, summary)
                    logger.info("Learning summary sent to %s", chat_id[:16])
                except Exception as exc:
                    logger.warning("Learning summary send failed: %s", exc)
            else:
                logger.info("Learning loop: no substantive output, skipping message")

        except asyncio.CancelledError:
            logger.info("Learning loop cancelled")
            break
        except Exception as exc:
            logger.error("Learning loop error: %s", exc)
            # Wait a bit before retrying on unexpected errors
            await asyncio.sleep(60)


def _count_new_sessions() -> int:
    """Count sessions created since the last curator review completed.

    Queries runtime.db sessions table and cron_run_log for the last
    'sys-curator' job completion time. Falls back to last 6 hours
    on first run when no cron_run_log record exists.

    Returns:
        Number of new sessions (0 means no new sessions to review).
    """
    if not os.path.isfile(RUNTIME_DB_PATH):
        logger.debug("runtime.db not found, assuming no new sessions")
        return 0

    conn = sqlite3.connect(RUNTIME_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        # Find the last completed sys-curator review
        last = conn.execute(
            "SELECT completed_at FROM cron_run_log "
            "WHERE job_id='sys-curator' AND status='ok' "
            "ORDER BY completed_at DESC LIMIT 1"
        ).fetchone()
        since = last["completed_at"] if last else None

        if since:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM sessions WHERE created_at > ?",
                (since,)
            ).fetchone()
        else:
            # First run — no cron_run_log record yet, fallback to last 6 hours
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM sessions "
                "WHERE created_at > datetime('now', '-6 hours', 'localtime')"
            ).fetchone()

        return row["cnt"] if row else 0
    except Exception as exc:
        logger.warning("_count_new_sessions: query failed: %s", exc)
        return 0
    finally:
        conn.close()
