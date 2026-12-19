"""技能候选（刻印出口 B）· Skill candidates — the imprint engine's second exit.

刻印时**一次读会话 ⇒ 两个出口**：

- **出口 A**：事实记忆 ⇒ 既有 ``MemoryGate`` 路径（``shepherd.memory.gate``）
- **出口 B**：**技能候选** ⇒ 本模块的候选队列

三条不可动摇的边界（用户裁定）：

1. 🔴 **出口 B 失败绝不影响出口 A** —— 记忆是资产，候选只是线索。
   本模块的所有公开入口**绝不抛异常**（内部 try/except ⇒ 记日志 ⇒ 返回 0）。
2. 🔴 **候选 ≠ 技能** —— 刻印**只产候选**，**不直接生成技能**。
   本模块不写任何磁盘文件、不调用 ``SkillAutoCreator``；生成仍走既有
   ``SkillCreator`` ＋ 审批路径。
3. 🔴 **聚合提炼留在复盘** —— 单次会话里的一时做法**不算模式**；
   跨 ``>= min_sessions`` 次**独立会话**重复出现才够格（见 ``souls/review.md``
   铁律 5）。本模块只负责**如实记账**，聚合由复盘调用
   :meth:`SkillCandidateQueue.aggregate` 取用。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from shepherd.config_loader import DEFAULT_CONFIG

logger = logging.getLogger(__name__)

# ── 默认值 · Defaults ──────────────────────────────────────
# 🔴 **唯一真源** = ``config_loader.DEFAULT_CONFIG['memory']['imprint']`` ——
# 本模块不另抄一份数字（调用方按需覆盖，例如 profile 配置）。
_IMPRINT_DEFAULTS: dict[str, Any] = (
    (DEFAULT_CONFIG.get("memory") or {}).get("imprint") or {}
)
DEFAULT_MIN_SESSIONS = int(_IMPRINT_DEFAULTS["min_sessions"])      # 跨 ≥3 次独立会话才算模式
DEFAULT_MIN_CONFIDENCE = float(_IMPRINT_DEFAULTS["min_confidence"])  # 低于此值的候选不落库
DEFAULT_MAX_CANDIDATES = int(_IMPRINT_DEFAULTS["max_candidates"])  # 单次刻印最多产几个（宁缺毋滥）

# ── LLM 模式识别 Prompt ────────────────────────────────────

PATTERN_SYSTEM_PROMPT = """你是一个技能模式识别器。从以下对话中识别**可复用的做法**（技能候选）。

规则：
1. 只识别**可复用**的做法：一套「遇到 X 就按 Y 做」的稳定路径。
   一次性任务、闲聊、单纯的知识问答都不算。
2. 每条候选格式：pattern | title | trigger | confidence
   - pattern：稳定的英文短标识（小写+连字符，如 verify-before-commit）
   - title：一句话中文标题（这个技能做什么）
   - trigger：什么时候该用它（中文，具体场景，不要"需要时使用"这类空话）
   - confidence：0.0-1.0，低于 0.6 的不要输出
3. 🔴 你**只产候选，不建技能**——不要输出技能文档、不要写文件。
4. 宁缺毋滥。没有任何值得沉淀的做法，就输出"无"。
5. 同一条 pattern 只出现一次。"""


@dataclass
class SkillCandidateDraft:
    """LLM 识别出的一条候选（尚未落库）· One recognised candidate (not yet queued)."""

    pattern: str
    title: str = ""
    trigger: str = ""
    confidence: float = 0.0


@dataclass
class SkillCandidateRecord:
    """候选队列里的一行 · One row in the candidate queue."""

    pattern: str
    profile_id: str = ""
    user_id: str = ""
    title: str = ""
    trigger: str = ""
    confidence: float = 0.0
    session_count: int = 0            # 出现过的**独立会话**数（去重后）
    session_digests: list[str] = field(default_factory=list)
    status: str = "pending"           # pending | promoted | rejected
    created_at: str = ""
    updated_at: str = ""
    source: str = "imprint"           # imprint（刻印出口 B）| handoff（验收通过后的 delta）
    source_ref: str = ""              # handoff 来源：delivery_id（可追溯到验收）

    def is_eligible(self, min_sessions: Optional[int] = None) -> bool:
        """是否已达「模式」门槛（跨 N 次独立会话）· Cross-session threshold met.

        ⚠️ 门槛**不写死在记录里**：它属于队列的配置（``memory.imprint.min_sessions``）
        —— 传参或取队列口径，避免「配置改了、这张单子还按旧数判」。
        """
        threshold = DEFAULT_MIN_SESSIONS if min_sessions is None else int(min_sessions)
        return self.session_count >= threshold


# ═══════════════════════════════════════════════
# 模式识别 · Pattern extraction（出口 B 的「读」）
# ═══════════════════════════════════════════════

class SkillPatternExtractor:
    """从会话里识别技能候选 · Recognise skill candidates from a session.

    ⚠️ 与 ``MemoryGate`` 共用同一份对话格式化（``_format_dialogue``）——
    两个出口**读的是同一次会话**，格式只应有一个真源。
    """

    def __init__(
        self,
        llm_callable: Callable,
        *,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
    ):
        self._llm = llm_callable
        self.min_confidence = min_confidence
        self.max_candidates = max_candidates

    async def extract(self, messages: list[dict[str, Any]]) -> list[SkillCandidateDraft]:
        """识别候选 · Extract candidates. 失败 ⇒ 空列表（绝不抛）。"""
        human = [m for m in messages if m.get("role") in ("user", "assistant")]
        if len(human) < 2:
            return []

        from ..memory.gate import MemoryGate  # 单一真源：对话格式化

        dialogue = MemoryGate._format_dialogue(human)
        try:
            raw = await self._llm(
                [{
                    "role": "user",
                    "content": (
                        f"对话：\n{dialogue}\n\n"
                        "输出格式（每行一条，无候选则输出「无」）：\n"
                        "pattern | title | trigger | confidence"
                    ),
                }],
                system=PATTERN_SYSTEM_PROMPT,
            )
        except Exception as exc:  # noqa: BLE001 - 出口 B 自己兜住
            logger.warning("SkillPatternExtractor: LLM 调用失败: %s", exc)
            return []

        if isinstance(raw, dict):
            raw = raw.get("content", "")
        elif not isinstance(raw, str):
            raw = str(raw)

        drafts = self._parse_response(raw)
        drafts = [d for d in drafts if d.confidence >= self.min_confidence]
        return drafts[: self.max_candidates]

    @staticmethod
    def _parse_response(text: str) -> list[SkillCandidateDraft]:
        """解析行式输出：``pattern | title | trigger | confidence``"""
        drafts: list[SkillCandidateDraft] = []
        seen: set[str] = set()
        for line in (text or "").strip().split("\n"):
            line = line.strip()
            if not line or line in ("无", "none", "None", "-"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 4:
                continue
            pattern, title, trigger, conf_str = parts[0], parts[1], parts[2], parts[3]
            try:
                confidence = float(conf_str)
            except ValueError:
                continue
            if not pattern or not (0.0 <= confidence <= 1.0):
                continue
            key = _normalize_pattern(pattern)
            if key in seen:
                continue
            seen.add(key)
            drafts.append(SkillCandidateDraft(
                pattern=key, title=title, trigger=trigger, confidence=confidence,
            ))
        return drafts


def _normalize_pattern(pattern: str) -> str:
    """候选指纹归一化：小写 + 连字符 · Normalise the pattern fingerprint.

    归一化的目的：同一套做法换个人来写、多几个空格、大小写不同 ⇒ 仍算**同一条**，
    否则「跨会话重复」永远数不出来。
    """
    return "-".join(
        part for part in
        pattern.strip().lower().replace("_", "-").replace(" ", "-").split("-")
        if part
    )


def session_digest(session_id: str, profile_id: str = "") -> str:
    """会话指纹 · Session fingerprint.

    ⚠️ **不存会话原文**（红线纪律：不写真实 id）。取哈希前 16 位，够区分、
    不可反查；同一会话重复刻印不会把计数刷上去（独立会话**去重**）。
    """
    raw = f"{profile_id}|{session_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ═══════════════════════════════════════════════
# 候选队列 · Candidate queue（出口 B 的「写」）
# ═══════════════════════════════════════════════

_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_candidates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id    TEXT    NOT NULL DEFAULT '',
    user_id       TEXT    NOT NULL DEFAULT '',
    pattern       TEXT    NOT NULL,
    title         TEXT    NOT NULL DEFAULT '',
    trigger_text  TEXT    NOT NULL DEFAULT '',
    confidence    REAL    NOT NULL DEFAULT 0.0,
    session_count INTEGER NOT NULL DEFAULT 0,
    session_digests TEXT  NOT NULL DEFAULT '[]',
    status        TEXT    NOT NULL DEFAULT 'pending',
    created_at    TEXT    NOT NULL DEFAULT '',
    updated_at    TEXT    NOT NULL DEFAULT '',
    source        TEXT    NOT NULL DEFAULT 'imprint',
    source_ref    TEXT    NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_candidates_key
    ON skill_candidates(profile_id, user_id, pattern);
CREATE INDEX IF NOT EXISTS idx_skill_candidates_status
    ON skill_candidates(status);
"""

#: 只加不删的自愈列（0.3.1 · L3）：旧库没有来源列 ⇒ ``ALTER TABLE ADD COLUMN``，
#: 存量行取默认值（``imprint`` / 空串），旧数据照旧可读可消费。
_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source", "TEXT NOT NULL DEFAULT 'imprint'"),
    ("source_ref", "TEXT NOT NULL DEFAULT ''"),
)


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """旧 ``skill_candidates`` 表补来源列（只加不删 · 与 ``_SCHEMA`` 同构）。"""
    try:
        existing = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(skill_candidates)")
        }
    except Exception:  # noqa: BLE001 - 表还没建 / 库只读 ⇒ 让后续建表语句处理
        return
    for name, ddl in _ADDED_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE skill_candidates ADD COLUMN {name} {ddl}")
        except Exception:  # noqa: BLE001 - 并发补列 / 旧库锁 ⇒ 下一次连接再试
            continue


class SkillCandidateQueue:
    """技能候选项队列 · Queue of skill candidates.

    **独立落库**：自建表 + 自开连接（``sqlite3``），与 ``MemoryBackend`` 的
    连接互不依赖 —— 这正是「出口 B 失败不影响出口 A」在存储层的落实。

    Args:
        db_path: SQLite 文件（与记忆同库不同表；缺省 = 由调用方显式传入）。
        extractor: 模式识别器；缺省自建（需要 ``llm_callable``）。
        llm_callable: LLM 调用（仅当未传 *extractor* 时使用）。
        min_sessions: 模式门槛（跨几次独立会话才算模式）。
    """

    def __init__(
        self,
        db_path: str,
        *,
        extractor: Optional[SkillPatternExtractor] = None,
        llm_callable: Optional[Callable] = None,
        min_sessions: int = DEFAULT_MIN_SESSIONS,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        enabled: bool = True,
    ):
        self.db_path = os.path.expanduser(db_path)
        self.min_sessions = int(min_sessions)
        self.enabled = bool(enabled)
        self.extractor = extractor
        if self.extractor is None and llm_callable is not None:
            self.extractor = SkillPatternExtractor(
                llm_callable,
                min_confidence=min_confidence,
                max_candidates=max_candidates,
            )

    # ── 出口 B 的唯一入口 ─────────────────────────

    async def record_from_session(
        self,
        messages: list[dict[str, Any]],
        *,
        session_id: str,
        profile_id: str = "",
        user_id: str = "",
    ) -> int:
        """刻印时调用：识别 + 落候选队列 · Recognise then queue.

        🔴 **绝不抛**：任何失败都静默降级（记日志 / 返回 0）——
        出口 A 的落库在本函数返回之前已经完成，不受这里影响。

        Returns:
            本次**新增**的候选条数（更新已有候选不计入）。
        """
        if not self.enabled or self.extractor is None:
            return 0
        if not (profile_id or "").strip():
            logger.warning(
                "SkillCandidateQueue.record_from_session: empty profile_id — "
                "refusing to extract an unattributed candidate"
            )
            return 0
        try:
            drafts = await self.extractor.extract(messages)
            if not drafts:
                return 0
            return self.record(
                drafts,
                digest=session_digest(session_id, profile_id),
                profile_id=profile_id,
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - 出口 B 自己兜住
            logger.warning(
                "SkillCandidateQueue: 出口 B 失败（记忆/出口 A 不受影响）: %s", exc
            )
            return 0

    # ── 记账 ──────────────────────────────────────

    def record(
        self,
        drafts: list[SkillCandidateDraft],
        *,
        digest: str,
        profile_id: str = "",
        user_id: str = "",
        source: str = "imprint",
        source_ref: str = "",
    ) -> int:
        """把候选写入队列（同 pattern ⇒ 累加**独立会话**计数）。

        ``profile_id`` 必填：候选是**按 profile 归属**的队列（读路径未给
        profile 一律 fail closed），写入无归属的行只会变成「谁也读不到的孤儿」。
        缺 ``profile_id`` ⇒ 记日志并返回 0（本模块公开入口绝不抛）。

        ``source`` / ``source_ref``（0.3.1 · L3）：来源标记（缺省 ``imprint`` =
        刻印出口 B，保持既有行为；``handoff`` = 验收通过后的 candidate delta，
        ``source_ref`` 是 handoff 的 delivery_id）。已存在的行**不改**原来源。

        Returns:
            新增条数（重复出现只递增 ``session_count`` + ``confidence``）。
        """
        pid = (profile_id or "").strip()
        if not pid:
            logger.warning(
                "SkillCandidateQueue.record: empty profile_id — refusing to queue "
                "an unattributed candidate"
            )
            return 0
        source_name = (source or "imprint").strip() or "imprint"
        source_ref_s = str(source_ref or "").strip()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        added = 0
        with self._connect() as conn:
            for draft in drafts:
                key = _normalize_pattern(draft.pattern)
                if not key:
                    continue
                row = conn.execute(
                    "SELECT id, confidence, session_digests FROM skill_candidates "
                    "WHERE profile_id=? AND user_id=? AND pattern=?",
                    (pid, user_id, key),
                ).fetchone()

                if row is None:
                    conn.execute(
                        "INSERT INTO skill_candidates"
                        "(profile_id, user_id, pattern, title, trigger_text,"
                        " confidence, session_count, session_digests, status,"
                        " created_at, updated_at, source, source_ref)"
                        " VALUES(?,?,?,?,?,?,?,?, 'pending', ?, ?, ?, ?)",
                        (
                            pid, user_id, key, draft.title, draft.trigger,
                            draft.confidence, 1, json.dumps([digest], ensure_ascii=False),
                            now, now, source_name, source_ref_s,
                        ),
                    )
                    added += 1
                    continue

                # 已存在 ⇒ 追加会话指纹（去重）+ 保留较高置信度
                try:
                    digests = json.loads(row[2] or "[]")
                except Exception:  # noqa: BLE001
                    digests = []
                if digest not in digests:
                    digests.append(digest)
                conn.execute(
                    "UPDATE skill_candidates SET session_count=?, session_digests=?,"
                    " confidence=?, updated_at=? WHERE id=?",
                    (
                        len(digests), json.dumps(digests, ensure_ascii=False),
                        max(float(row[1] or 0.0), draft.confidence), now, row[0],
                    ),
                )
        if added:
            logger.info(
                "SkillCandidateQueue: 新增 %d 条候选（累计入队 %d 条输入）",
                added, len(drafts),
            )
        return added

    # ── 聚合（由复盘调用，不在刻印路径上）─────────

    def aggregate(
        self,
        *,
        min_sessions: Optional[int] = None,
        profile_id: str = "",
    ) -> list[SkillCandidateRecord]:
        """取出**本 profile 的、已达模式门槛的**候选 · Candidates that crossed the threshold.

        铁律：跨 ``>= min_sessions`` 次**独立会话**才够格 —— 单次会话里的
        一时做法不是模式。本方法只**选出**，不生成技能（生成走既有
        ``SkillCreator`` ＋ 审批路径）。

        🔴 ``profile_id`` 必填（profile 作用域）：未传 / 为空 ⇒ 返回空列表并记
        日志 —— **不得**默认返回全体 profile 的聚合（跨 profile 混读，issue #89）。
        """
        pid = (profile_id or "").strip()
        if not pid:
            logger.warning(
                "SkillCandidateQueue.aggregate: empty profile_id — returning no rows "
                "(never aggregate across profiles)"
            )
            return []
        threshold = self.min_sessions if min_sessions is None else int(min_sessions)
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM skill_candidates WHERE status='pending'"
                " AND profile_id=? AND session_count>=?"
                " ORDER BY session_count DESC, confidence DESC",
                (pid, threshold),
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def pending(self, *, limit: int = 20, profile_id: str = "") -> list[SkillCandidateRecord]:
        """本 profile 的待处理候选（未达门槛的也在内，供人查看）· Pending for one profile.

        ``profile_id`` 必填：未传 / 为空 ⇒ 空列表（fail closed，不返回全员聚合）。
        """
        pid = (profile_id or "").strip()
        if not pid:
            logger.warning(
                "SkillCandidateQueue.pending: empty profile_id — returning no rows"
            )
            return []
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM skill_candidates WHERE status='pending'"
                " AND profile_id=?"
                " ORDER BY session_count DESC, confidence DESC LIMIT ?",
                (pid, int(limit)),
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def mark_status(self, pattern: str, status: str, *, profile_id: str = "", user_id: str = "") -> int:
        """标记候选状态（``promoted`` = 已交给生成 + 审批路径）。

        ``profile_id`` 必填：为空 ⇒ 拒绝修改（返回 0）—— 否则空串会命中
        ``profile_id=''`` 的缺失归属旧行（把别人的旧候选当自己的改）。
        """
        pid = (profile_id or "").strip()
        if not pid:
            logger.warning(
                "SkillCandidateQueue.mark_status: empty profile_id — refusing update"
            )
            return 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE skill_candidates SET status=?, updated_at=?"
                " WHERE pattern=? AND profile_id=? AND user_id=?",
                (status, now, _normalize_pattern(pattern), pid, user_id),
            )
            return cur.rowcount

    def stats(self, *, profile_id: str = "") -> dict[str, int]:
        """本 profile 的队列概览（总数 / 达标数）· Queue stats for one profile.

        ``profile_id`` 必填：未传 / 为空 ⇒ 全 0（fail closed，不返回全员聚合）。
        """
        pid = (profile_id or "").strip()
        if not pid:
            logger.warning(
                "SkillCandidateQueue.stats: empty profile_id — returning zero stats"
            )
            return {"pending": 0, "eligible": 0, "min_sessions": self.min_sessions}
        with self._connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM skill_candidates"
                " WHERE status='pending' AND profile_id=?",
                (pid,),
            ).fetchone()[0]
            ready = conn.execute(
                "SELECT COUNT(*) FROM skill_candidates WHERE status='pending'"
                " AND profile_id=? AND session_count>=?",
                (pid, self.min_sessions),
            ).fetchone()[0]
        return {"pending": int(total), "eligible": int(ready), "min_sessions": self.min_sessions}

    # ── 存储 ──────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        """自开连接（不与记忆后端共用）· Own connection, independent of memory."""
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.executescript(_SCHEMA)
            _ensure_columns(conn)
            conn.commit()
        except Exception:  # noqa: BLE001 - 建表幂等；读路径也能先跑
            pass
        return conn


def _row_to_record(row: sqlite3.Row) -> SkillCandidateRecord:
    try:
        digests = json.loads(row["session_digests"] or "[]")
    except Exception:  # noqa: BLE001
        digests = []
    keys = row.keys() if hasattr(row, "keys") else []
    return SkillCandidateRecord(
        pattern=row["pattern"],
        profile_id=row["profile_id"],
        user_id=row["user_id"],
        title=row["title"],
        trigger=row["trigger_text"],
        confidence=float(row["confidence"] or 0.0),
        session_count=int(row["session_count"] or 0),
        session_digests=list(digests),
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        source=(row["source"] if "source" in keys else "imprint") or "imprint",
        source_ref=(row["source_ref"] if "source_ref" in keys else "") or "",
    )
