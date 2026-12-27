"""分身（具现）生命周期 · Avatar incarnations — numbering, attribution, quotas.

依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C（v2.3 补入 · 含 v2.3.1 订正）+ 决策记录 v2.2 ③/④
  ``设计文档「批处理规模拆分」`` §三（C → C1 / C2 / C3）

C1 三件事（号数标识）· Scope C1 (numbering — 已落地):
  ① **号数分配器** —— 唯一 · 单调递增 · 持久化 · 用完即弃（**不复用**）
  ② **归属标识** —— 每条分身记录可追溯 ``{本体 agent, 号数, Story, 起止时间}``
  ③ **名称生成** —— ``<本体名>·<N>号``（**本体名不带号**）

C2 四件事（并发额度与挂起语义）· Scope C2 (quotas — 本模块补入):
  ① **并发额度计数** —— 「活跃」分身 ≤ ``max_active_per_agent``（默认 3）；
     **挂起态不计入活跃额度**
  ② **全局上限** —— 跨本体合计 ≤ ``max_active_global``（默认 12）
  ③ **可配置** —— 上限从**既有配置体系**读取（``config_loader``），**禁止硬编码常量**
  ④ **挂起单独上限** —— 挂起数 ≤ ``max_suspended``（默认 20）；**超限时任务不丢**：
     该任务**不进入挂起态**，回队列等待（延后但不丢）+ 写信号告警。
     🚫 **禁止用「拒绝」实现上限** —— 拒绝 = 丢任务。

🔴 为什么上限不能被「拍脑袋」掉（附录 C.2 · 别让后人删）:

  > 上限**不是**拍脑袋的产物 —— 它是**公理 A1（单上下文单线程）在资源维度上的
  > 必然推论**。**拍脑袋的只是「那个数字」。**

  所以「暂时不会出现 4 号」**不能作为设计依据**，必须是**行为定义**；
  否则第 4 个真的来了，就是又一次**静默失败**（正是这一整轮在修的病）。
  数字既然是可以拍的，就必须做成**可调项** —— 这是对「拍脑袋」唯一正确的处理方式。

  「**挂起不占额度**」的理由：核心特色「**冻结不占资源 —— 挂起 = 一条记录，
  不是一个活着的进程**」的直接推论。若挂起也占额度，3 个挂起就把额度占满
  → **死锁**（挂着等审批，审批又在等额度）。

⚠️ C2 **不做**的事（边界 · Out of scope，属 C3）:
  - **队列的持久化与提升**（「一个分身结束 → 立即拉起队列头」的活性规则）→ C3
    ⇒ 本模块只产出**判断**（``QuotaDecision``）与**队列载荷**（``queue_entry``），
      不落队列、不提升。
  - 审批挂起路径（``core/loop.py``）→ A 系列，已落地勿动。

为什么号数必须唯一 · Why the number must be unique (附录 C.1 推论 2):
  1. **归属需要唯一** —— 记忆回流必须能指认「这条经验是哪一次分身产生的」
  2. **复用会在展示层再造身份混淆** —— 若号数复用，人类看到「本体A·1号」昨天
     与今天的发言，会误判成**同一个持续存在的个体**（决策记录 ③ 理由 2）

⚠️ 两个正交的维度 · Two orthogonal axes（附录 C.1 订正）:
  - **并发上限** 约束「同时最多几个在跑」→ 上限管并发
  - **号数** 约束「这一次分身叫什么」→ 号数管标识
  「**上限管并发，号数管标识。**」因此**号数会超过 3**（会出现 4 号、5 号……），
  **号数序列不设上限** —— 上限只拦「同时活跃数」，从不拦「号数」。

⚠️ 守界线（决策记录 ③ / ④）· Boundary:
  号数**不是人类可寻址的门牌号** —— 人类仍然只跟**本体**说话；号数只用于
  **本体内部与自己对话**与**只读展示**（展示时写「本体A · 2号」，而不是把
  「2号」当成一个独立个体看待）。

语义自洽 · Semantic alignment（附录 C.1 推论 4）:
  **本体永远无号，分身永远有号** —— 「有号」这件事本身就表示「这是一次性的」。

复用既有基础（不另起一套）· Reuse, don't reinvent:
  - 「**具现**」= ``session_id``（**现场 id**：唤醒现场，不是 runtime 会话表
    ``sessions.id``；真实 runtime 会话 id 另存 ``gateway_session_id``，未知为空串）
  - 「**脉络**」= ``story_id``（沿用 flow story id 口径，同 ``story_session_bindings``）
  - 跨体系字段沿用 016 的 ``scope`` / ``flute_conv_id``
  - 本体**显示名**取自既有 ``profile_registry.name``（memory.db），不新建名字表
  - 落库位置沿用 B 类审批先例（``flow/phase_approval.py``）：**flow.db**，
    ``flow/db.py::ensure_schema()`` 幂等自愈（flow.db 表不走版本化迁移）
  - **上限**取 ``config_loader``（内置默认 + shared.yaml + profile.yaml 三层）
  - **告警**取 ``memory/shared.py`` 共享记忆信号（与 B 类审批同一条通路）

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .. import config_loader as _config_loader
from . import db as _flow_db

logger = logging.getLogger(__name__)

# ── 常量 · Constants ─────────────────────────────────────────────────

# 跨体系作用域（口径与 migrations/016 的 story_session_bindings.scope 一致）
SCOPE_INTERNAL = "internal"   # Shepherd 内部会话
SCOPE_FLUTE = "flute"         # 跨体系协作（经 flute conversation 关联）
VALID_SCOPES: tuple[str, ...] = (SCOPE_INTERNAL, SCOPE_FLUTE)

# 生命周期状态（C2 补入）· Lifecycle states
#   active    —— 活跃分身：**占**并发额度
#   suspended —— 挂起分身：**不占**并发额度，但占**挂起上限**
#   released  —— 已结束（「止」已记）· 不变式：released ⟺ ended_at IS NOT NULL
STATE_ACTIVE = "active"
STATE_SUSPENDED = "suspended"
STATE_RELEASED = "released"
VALID_STATES: tuple[str, ...] = (STATE_ACTIVE, STATE_SUSPENDED, STATE_RELEASED)

# 结束原因（C1 只区分「正常释放」与调用方自定义；C2 补「挂起」）
END_REASON_RELEASED = "released"
END_REASON_SUSPENDED = "suspended"

# 额度判定结果 · Quota outcomes
#   applied  —— 判定通过，动作已生效（分身已启动 / 已挂起 / 已唤醒）
#   deferred —— 额度已满：**这一次不做**，任务回队列等待（延后但**不丢**）
#   noop     —— 无操作（幂等：已挂起 / 已结束）
OUTCOME_APPLIED = "applied"
OUTCOME_DEFERRED = "deferred"
OUTCOME_NOOP = "noop"

# 推迟原因（**不是拒绝**）· Deferral reasons
# 🔴 超限的三种候选行为里只有「排队等空槽」是安全的（附录 C.2）：
#    硬拒绝 → 丢任务；回收最老的 → 打断正在做的工作；排队 → 唯一安全。
DEFER_ACTIVE_PER_AGENT = "active_quota_per_agent"   # 该本体活跃分身已达上限
DEFER_ACTIVE_GLOBAL = "active_quota_global"         # 全局活跃分身已达上限
DEFER_SUSPENDED = "suspended_quota"                 # 该本体挂起分身已达上限

# 队列载荷的 kind（C3 持久队列按此入库；本模块**只产出载荷，不落队列**）
QUEUE_KIND_ACQUIRE = "acquire"
QUEUE_KIND_SUSPEND = "suspend"
QUEUE_KIND_RESUME = "resume"

# 告警信号 predicate（复用 memory/shared.py 共享记忆信号 · 与 B 类审批同一通路）
PREDICATE_AVATAR_QUOTA = "avatar_quota"

# i18n 键（缺失即回退键名 —— 绝不因文案问题阻断额度判定）
_REASON_KEYS: dict[str, str] = {
    DEFER_ACTIVE_PER_AGENT: "avatar.reason_active_per_agent",
    DEFER_ACTIVE_GLOBAL: "avatar.reason_active_global",
    DEFER_SUSPENDED: "avatar.reason_suspended",
}

# 号数下界：**本体无号，分身从 1 号起**（不存在 0 号）
MIN_AVATAR_NUMBER = 1

# 分身名形态：``<本体名>·<N>号``（· = U+00B7，与设计文档逐字一致）
AVATAR_NAME_SEP = "\u00b7"          # ·
AVATAR_NAME_SUFFIX = "号"
_AVATAR_NAME_RE = re.compile(r"^(?P<host>.+?)\u00b7(?P<number>\d+)号$")

# 并发申请的最大重试次数：``BEGIN IMMEDIATE`` 已把并发串行化，
# 重试只是**唯一约束的兜底**（万一锁语义被绕过，靠 UNIQUE(agent, number) 拦下）。
_ALLOC_MAX_ATTEMPTS = 8

# 上限配置路径（唯一真源 = config_loader.DEFAULT_CONFIG，见其注释）
CONFIG_SECTION = "flow"
CONFIG_SUBSECTION = "avatar"
CONFIG_KEYS = ("max_active_per_agent", "max_active_global", "max_suspended")

# 功能开关路径（唯一真源 = config_loader.DEFAULT_CONFIG，见其注释）
# 命名规范 ``<域>.<功能>.enabled`` · 规范：设计文档「功能开关规范」§二①②
CONFIG_ENABLED_KEY = "enabled"
FEATURE_FLAG_PATH = f"{CONFIG_SECTION}.{CONFIG_SUBSECTION}.{CONFIG_ENABLED_KEY}"


# ── 数据类 · Data class ──────────────────────────────────────────────

@dataclass
class AvatarIncarnation:
    """一次分身具现 · One avatar incarnation.

    字段对齐设计文档附录 C（① 号数分配器 + ② 归属标识）：
    ``{本体 agent, 号数, Story, 起止时间}``，另带**具现标识**（``session_id`` = 现场 id）
    与跨体系字段（``scope`` / ``flute_conv_id`` —— 沿用 016 词汇）。
    ``gateway_session_id`` 是**真实 runtime 会话 id**（``sessions.id``，只在已知时
    写入；cron / internal 等通道没有就留空串 = 未知）；两者**不是**同一个标识。

    ``state`` 是 C2 补入的**生命周期**字段（``active`` / ``suspended`` / ``released``）：
    **挂起 = 一条记录，不是一个活着的进程** → 挂起态不占并发额度。

    ⚠️ 本对象描述「**哪一次分身**」与「**它现在是什么状态**」；
    排队 / 提升（C3）不在本模块。
    """

    agent: str                    # 本体 agent（profile id）· host identity
    number: int                   # 号数 N（唯一 · 单调递增 · 用完即弃）
    record_id: int = 0            # 行号（同号数的历史留痕可查）
    story_id: str = ""            # 脉络 · Story
    session_id: str = ""          # 具现 · 现场 id（不是 sessions.id）
    gateway_session_id: str = ""  # 真实 runtime 会话 id（sessions.id；空串 = 未知）
    scope: str = SCOPE_INTERNAL   # internal | flute（沿用 016 词汇）
    flute_conv_id: str = ""       # 跨体系协作时的 flute conversation id
    state: str = STATE_ACTIVE     # active | suspended | released（C2）
    started_at: str = ""          # 起 · 本地时间字符串
    ended_at: str = ""            # 止 · 空 = 在用
    end_reason: str = ""          # 结束原因（空 = 未结束）

    # ── 状态判定 · State checks ──

    def is_open(self) -> bool:
        """是否仍在用（未释放）· Still open (not released).

        两个条件取合取：``state != released`` **且** 未记「止」——
        任一维度显示已结束即视为已结束（防半迁移 / 手改数据把已结束的分身
        算回额度里）。
        """
        return self.state != STATE_RELEASED and not self.ended_at

    def is_active(self) -> bool:
        """是否**活跃**（占并发额度）· Active → consumes the concurrency quota."""
        return self.is_open() and self.state == STATE_ACTIVE

    def is_suspended(self) -> bool:
        """是否**挂起**（不占并发额度，占挂起上限）· Suspended → no concurrency slot."""
        return self.is_open() and self.state == STATE_SUSPENDED

    # ── ③ 名称生成 · Name generation ──

    @property
    def host(self) -> str:
        """本体名（**不带号**）· Host display name, resolved via ``profile_registry``."""
        return display_name(self.agent)

    @property
    def name(self) -> str:
        """分身名 ``<本体名>·<N>号`` · Avatar display name.

        本体名经 ``display_name()`` 解析（既有 ``profile_registry``，失败回退
        agent id）—— 因此同一条记录在展示层始终写作「本体A · 2号」，
        而**本体**始终是「本体A」。
        """
        return avatar_name(self.host, self.number)

    def to_dict(self) -> dict[str, Any]:
        """序列化（归属可查 / 只读展示 / 调试）· Serialize for query & read-only display."""
        return {
            "agent": self.agent,            # 本体 agent
            "number": self.number,          # 号数
            "name": self.name,              # 分身名 <本体名>·<N>号
            "host": self.host,              # 本体名（不带号）
            "record_id": self.record_id,
            "story_id": self.story_id,      # Story
            "session_id": self.session_id,
            "gateway_session_id": self.gateway_session_id,
            "scope": self.scope,
            "flute_conv_id": self.flute_conv_id,
            "state": self.state,            # active | suspended | released（C2）
            "started_at": self.started_at,  # 起
            "ended_at": self.ended_at,      # 止（空 = 在用）
            "end_reason": self.end_reason,
            "open": self.is_open(),
            "active": self.is_active(),
            "suspended": self.is_suspended(),
        }


# ── ③ 名称生成 · Name generation ─────────────────────────────────────

def avatar_name(host: str, number: int) -> str:
    """生成分身名 ``<本体名>·<N>号`` · Build an avatar name.

    🔴 **本体名不带号**（附录 C.1 推论 4）：传入的本体名若**本身已是分身名**
    （形如 ``本体A·1号``），直接报错 —— 否则会生成 ``本体A·1号·2号``，
    把「一次性的分身」当成「本体」再套一层，语义立刻自相矛盾。

    Args:
        host: 本体名（如 ``本体A``）；**不得带号**
        number: 号数 N（≥ 1）

    Raises:
        ValueError: 本体名为空 / 本体名带号 / 号数 < 1
    """
    host = (host or "").strip()
    if not host:
        raise ValueError("host name is required (avatar name = '<host>\u00b7<N>号')")
    if is_avatar_name(host):
        raise ValueError(
            f"host name must carry NO number, got {host!r} "
            "(本体永远无号；分身名不能再作为本体名)"
        )
    if isinstance(number, bool) or not isinstance(number, int):
        raise ValueError(f"number must be an int, got {number!r}")
    if number < MIN_AVATAR_NUMBER:
        raise ValueError(
            f"number must be >= {MIN_AVATAR_NUMBER}, got {number!r} (本体无号，分身从 1 号起)"
        )
    return f"{host}{AVATAR_NAME_SEP}{number}{AVATAR_NAME_SUFFIX}"


def is_avatar_name(name: str) -> bool:
    """``name`` 是否**已是分身名**（``<本体名>·<N>号``）· Is this already an avatar name?"""
    return _AVATAR_NAME_RE.match((name or "").strip()) is not None


def host_of(name: str) -> str:
    """从分身名取回**本体名**（不带号）· Extract the host name from an avatar name.

    不是分身名 → 原样返回（本体名本来就无号，这是最常见的情形）。
    """
    name = (name or "").strip()
    m = _AVATAR_NAME_RE.match(name)
    return m.group("host") if m else name


def number_of(name: str) -> int:
    """从分身名取回号数 · Extract the avatar number.

    Raises:
        ValueError: ``name`` 不是分身名
    """
    m = _AVATAR_NAME_RE.match((name or "").strip())
    if m is None:
        raise ValueError(f"not an avatar name: {name!r} (expected '<host>\u00b7<N>号')")
    return int(m.group("number"))


def display_name(agent: str) -> str:
    """本体显示名 · Host display name（复用既有 ``profile_registry.name``）.

    解析顺序：``profile_registry.name`` → 回退 ``agent`` id。
    **永不抛错** —— 展示层不该因为查不到名字而失败（查不到就显示 id，
    这是「可发现的缺失」而不是「静默的错误值」）。
    """
    agent = (agent or "").strip()
    if not agent:
        return ""
    name = ""
    try:
        conn = sqlite3.connect(_memory_db_path(), timeout=5)
        try:
            row = conn.execute(
                "SELECT name FROM profile_registry WHERE id = ?", (agent,)
            ).fetchone()
        finally:
            conn.close()
        name = (row[0] or "").strip() if row else ""
    except sqlite3.Error as exc:  # 库不存在 / 表不存在 / 锁 → 回退 id
        logger.debug("display_name fallback to agent id (%s): %s", agent, exc)
    return name or agent


# ── 连接 · Connection ────────────────────────────────────────────────

def _now() -> str:
    """本地时间字符串（与 SQLite ``datetime('now','localtime')`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _memory_db_path() -> str:
    """共享/记忆库路径（延迟 import，测试可 monkeypatch paths/env）."""
    from ..paths import get_memory_db_path

    return get_memory_db_path()


def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``flow.db.DB_PATH`` → 测试 monkeypatch 即生效）.

    ``timeout`` = busy_timeout：并发写时**等待锁**而不是立刻报 ``database is locked``
    （与 ``cron/storage.py`` 同口径）。
    """
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（含 ``avatar_incarnations``）就绪."""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("avatar: ensure_schema failed: %s", exc)


def _row_to_avatar(row: sqlite3.Row) -> AvatarIncarnation:
    keys = row.keys()

    def col(name: str, default: Any = "") -> Any:
        return row[name] if name in keys else default

    return AvatarIncarnation(
        agent=row["agent"],
        number=int(row["number"]),
        record_id=int(col("id", 0) or 0),
        story_id=col("issue_id"),
        session_id=col("session_id"),
        # 069：老库（没有该列）回退空串 = 未知（不猜）。
        gateway_session_id=col("gateway_session_id"),
        scope=col("scope", SCOPE_INTERNAL) or SCOPE_INTERNAL,
        flute_conv_id=col("flute_conv_id"),
        # 老库（C1 建表）无 state 列时回退「按有无「止」推断」——不回退成恒定
        # 'active'，否则已结束的分身会被算成活跃、把额度凭空占满。
        state=(col("state", "") or (STATE_ACTIVE if not col("ended_at") else STATE_RELEASED)),
        started_at=col("started_at"),
        ended_at=col("ended_at") or "",
        end_reason=col("end_reason"),
    )


# ── ① 号数分配器 · Number allocator ──────────────────────────────────

def allocate(
    agent: str,
    *,
    story_id: str = "",
    session_id: str = "",
    scope: str = SCOPE_INTERNAL,
    flute_conv_id: str = "",
    gateway_session_id: str = "",
    started_at: str = "",
    _conn: sqlite3.Connection | None = None,
) -> AvatarIncarnation:
    """申请一个**新号数**并登记归属 · Allocate a new number and record attribution.

    语义（附录 C.1）· Semantics:
      - **唯一** —— 同一本体（agent）内不重号；``UNIQUE(agent, number)`` 是硬约束
      - **单调递增** —— 号数 = ``该本体历史最大号 + 1``，**只增不减**
      - **用完即弃（不复用）** —— 释放 1 号后再申请，拿到的是 **2 号**，不是 1 号；
        即使 1/2/3 都释放过，下一个仍是 **4 号**
      - **持久化** —— 落在 flow.db，进程重启后仍从历史最大号继续
      - **不设上限** —— 号数是实例标识（上限管并发，号数管标识）；
        并发额度由 :func:`acquire` 把关，**本函数从不因额度拒绝**

    并发安全 · Concurrency:
      ``BEGIN IMMEDIATE``（写锁）让并发申请在 SQLite 层被**串行化**，
      因此「取最大号 → 插入」不是竞态；``UNIQUE(agent, number)`` 作为兜底，
      万一撞号则重取（重试上限 ``_ALLOC_MAX_ATTEMPTS``）。

    Args:
        agent: 本体 agent（profile id）· host identity
        story_id: 脉络 · Story（任务的身份在脉络上）
        session_id: 具现 · 现场 id（唤醒现场；**不是** ``sessions.id``）
        scope: ``internal`` | ``flute``（沿用 016 词汇）
        flute_conv_id: 跨体系协作时的 flute conversation id
        gateway_session_id: 真实 runtime 会话 id（``sessions.id``；未知留空，不猜）
        started_at: 起（默认取当前本地时间）
        _conn: 🔒 内部参数（C2 用）—— 传入一个**已持有写事务**的连接时，
            本函数在**该事务内**插入（不自开事务、不提交、不关闭，也不重试）。
            让「额度判定 + 号数分配」落在**同一个写事务**里：
            否则两个并发申请会各自看到「还差一个空位」，双双放行 → 超发。
            🚫 调用方必须已 ``BEGIN IMMEDIATE``（否则串行化失效）。

    Returns:
        AvatarIncarnation（``state=active``；``ended_at`` 为空 = 在用）

    Raises:
        ValueError: agent 为空 / scope 非法
        RuntimeError: 连续撞号超过重试上限（理论上不可达 —— fail loudly，不静默）
        sqlite3.IntegrityError: 仅在传入 ``_conn`` 时可能抛出（调用方事务内撞号 =
            串行化被绕过，属调用方 bug —— 不重试、不吞掉）
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required (号数按本体分配，本体不可匿名)")
    if scope not in VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope!r} (valid: {VALID_SCOPES})")

    owns_conn = _conn is None
    if owns_conn:
        _ensure_schema()
    started = started_at or _now()
    story_id = (story_id or "").strip()
    session_id = (session_id or "").strip()
    flute_conv_id = (flute_conv_id or "").strip()
    gateway_session_id = (gateway_session_id or "").strip()

    last_exc: Exception | None = None
    for _attempt in range(_ALLOC_MAX_ATTEMPTS):
        conn = _connect() if owns_conn else _conn
        try:
            if owns_conn:
                # 写锁：并发申请在 SQLite 层串行化（号数唯一不靠应用层时序）
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(number), 0) AS mx FROM avatar_incarnations WHERE agent = ?",
                (agent,),
            ).fetchone()
            number = int(row["mx"]) + 1
            cur = conn.execute(
                "INSERT INTO avatar_incarnations "
                "(agent, number, issue_id, session_id, scope, flute_conv_id, state, "
                "started_at, gateway_session_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (agent, number, story_id, session_id, scope, flute_conv_id,
                 STATE_ACTIVE, started, gateway_session_id),
            )
            record_id = int(cur.lastrowid or 0)
            if owns_conn:
                conn.commit()
        except sqlite3.IntegrityError as exc:
            if not owns_conn:
                # 调用方已持写锁 → 撞号说明串行化被绕过：不重试，直接抛（fail loudly）
                raise
            # 唯一约束兜底：撞号 → 重取（不静默吞掉，最后一次失败会抛 RuntimeError）
            conn.rollback()
            last_exc = exc
            logger.warning("avatar: number collision for %s, retrying (%s)", agent, exc)
            continue
        except Exception:
            if owns_conn:
                conn.rollback()
            raise
        finally:
            if owns_conn:
                conn.close()

        incarnation = AvatarIncarnation(
            agent=agent,
            number=number,
            record_id=record_id,
            story_id=story_id,
            session_id=session_id,
            gateway_session_id=gateway_session_id,
            scope=scope,
            flute_conv_id=flute_conv_id,
            state=STATE_ACTIVE,
            started_at=started,
        )
        logger.info(
            "Avatar incarnated: %s (agent=%s number=%s story=%s scene=%s gateway_session=%s)",
            incarnation.name, agent, number, story_id or "-", session_id or "-",
            gateway_session_id or "-",
        )
        return incarnation

    raise RuntimeError(
        f"avatar number allocation failed after {_ALLOC_MAX_ATTEMPTS} attempts "
        f"for agent={agent!r} (last error: {last_exc})"
    )


def release(
    agent: str,
    number: int,
    *,
    reason: str = END_REASON_RELEASED,
    ended_at: str = "",
) -> AvatarIncarnation | None:
    """释放一个分身（记「止」）· Release an avatar (record the end time).

    **幂等**：已释放的记录**不覆盖**原结束时间与原因，返回 ``None``。
    **不影响号数序列**：释放**不会**回收号数 —— 下一个分身仍拿更大的号
    （这就是「用完即弃」的判据）。
    **同时清出并发额度**：``state`` 置 ``released``（活跃 / 挂起都能释放）。
    ⚠️ 「释放 → 立即拉起队列头」的**提升动作属 C3**；本函数只改状态。

    Returns:
        被本次释放的记录；记录不存在 / 已释放 → ``None``。
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required")
    _ensure_schema()

    ended = ended_at or _now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE avatar_incarnations SET ended_at = ?, end_reason = ?, state = ? "
            "WHERE agent = ? AND number = ? AND ended_at IS NULL",
            (ended, reason or END_REASON_RELEASED, STATE_RELEASED, agent, int(number)),
        )
        changed = cur.rowcount > 0
        row = conn.execute(
            "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
            (agent, int(number)),
        ).fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if row is None or not changed:
        return None
    incarnation = _row_to_avatar(row)
    logger.info(
        "Avatar released: %s (agent=%s number=%s reason=%s)",
        incarnation.name, agent, number, incarnation.end_reason,
    )
    return incarnation


def release_session(
    session_id: str,
    *,
    reason: str = END_REASON_RELEASED,
    ended_at: str = "",
) -> list[AvatarIncarnation]:
    """按**具现**（会话）释放 · Release by incarnation (session).

    一个会话可能承载多次登记（重入 / 跨 Story），因此返回列表。
    幂等：已释放的不再重复处理。
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return []
    _ensure_schema()

    ended = ended_at or _now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        open_ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM avatar_incarnations "
                "WHERE session_id = ? AND ended_at IS NULL ORDER BY id",
                (session_id,),
            ).fetchall()
        ]
        if open_ids:
            marks = ",".join("?" * len(open_ids))
            conn.execute(
                f"UPDATE avatar_incarnations SET ended_at = ?, end_reason = ?, state = ? "
                f"WHERE id IN ({marks})",
                (ended, reason or END_REASON_RELEASED, STATE_RELEASED, *open_ids),
            )
        rows = [
            r for r in conn.execute(
                f"SELECT * FROM avatar_incarnations WHERE id IN ({','.join('?' * len(open_ids))}) "
                f"ORDER BY id",
                tuple(open_ids),
            ).fetchall()
        ] if open_ids else []
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return [_row_to_avatar(r) for r in rows]


# ── ② 归属标识 · Attribution ─────────────────────────────────────────

def get(agent: str, number: int) -> AvatarIncarnation | None:
    """精确取一条分身记录（本体 + 号数）· Exact lookup by (agent, number)."""
    records = _select(
        "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
        ((agent or "").strip(), int(number)),
    )
    return records[0] if records else None


def lookup(number: int, *, agent: str = "") -> list[AvatarIncarnation]:
    """**给一个号数，查归属** · Attribution lookup by number.

    号数只在**本体内部**唯一（``本体A·1号`` 与 ``本体B·1号`` 可以并存），
    因此 ``agent`` 缺省时返回**全部匹配**（显式返回多条，而不是静默只给一条 ——
    「静默取第一条」正是本设计要消灭的那种错）。

    Returns:
        匹配的记录列表（每条含 本体 agent + Story + 起止时间）；无匹配 → 空列表。
    """
    if agent:
        return _select(
            "SELECT * FROM avatar_incarnations WHERE number = ? AND agent = ? "
            "ORDER BY agent, number, id",
            (int(number), agent.strip()),
        )
    return _select(
        "SELECT * FROM avatar_incarnations WHERE number = ? ORDER BY agent, number, id",
        (int(number),),
    )


def list_incarnations(
    agent: str = "",
    *,
    active_only: bool = False,
    state: str = "",
    limit: int = 0,
) -> list[AvatarIncarnation]:
    """列分身记录（可按本体 / 状态过滤）· List incarnations.

    Args:
        agent: 本体过滤（空 = 全部本体）
        active_only: 只看**未闭合**的记录（``ended_at IS NULL``）——
            ⚠️ 它包含**挂起**的记录（挂起 = 未闭合），因为本参数说的是
            「这条记录的起止时间」是否已闭合，**不是**「占不占并发额度」。
            要「只看活跃（占额度）」请用 ``state=STATE_ACTIVE``。
        state: 按 C2 生命周期状态过滤（``active`` / ``suspended`` / ``released``）
        limit: 返回条数上限（0 = 不限）
    """
    if state and state not in VALID_STATES:
        raise ValueError(f"invalid state: {state!r} (valid: {VALID_STATES})")

    sql = "SELECT * FROM avatar_incarnations WHERE 1 = 1"
    params: list[Any] = []
    if agent:
        sql += " AND agent = ?"
        params.append(agent.strip())
    if active_only:
        sql += " AND ended_at IS NULL"
    if state:
        sql += " AND state = ?"
        params.append(state)
    sql += " ORDER BY agent, number, id"
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return _select(sql, tuple(params))


def _select(sql: str, params: tuple) -> list[AvatarIncarnation]:
    _ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [_row_to_avatar(r) for r in rows]


# ══════════════════════════════════════════════════════════════════════
# C2 · 并发额度与挂起语义 · Concurrency quotas & suspension semantics
# ══════════════════════════════════════════════════════════════════════
#
# 一句话 · In one line:
#   **上限管并发，号数管标识** —— 本节的每一个函数都在回答同一个问题：
#   「**此刻还能不能开一个新分身**」，而答案**永远不是「拒绝」**，
#   只能是「**可以**」或「**排队等空槽**」（附录 C.2）。
#
# 🔴 为什么超限不能「拒绝」也不能「回收最老的」（别让后人改成那样）:
#   - 硬拒绝 → **丢任务**（除非有持久队列接手）
#   - 回收最老的 → **打断正在做的工作**，直接破坏「分身被打散不失功」
#   - 排队等空槽 → **唯一安全**（本模块把「该排队」这件事变成显式判断结果）
#
# ⚠️ 本节的边界 · Boundary:
#   本模块**只做判断**，不落队列、不提升（那是 C3）；
#   判断结果 ``QuotaDecision`` 携带 ``queue_entry`` 载荷 —— C3 拿它入库即可。

@dataclass(frozen=True)
class AvatarLimits:
    """分身上限三元组 · Avatar quota triple.

    🔴 **数字可以拍，行为不能拍**（附录 C.2）：这里只有「数字」，
    「超限怎么办」写在 :func:`acquire` / :func:`suspend` / :func:`resume` 里。

    来源永远是配置（``config_loader``），**代码里不得再抄一份默认** ——
    ``DEFAULT_AVATAR_LIMITS`` 也是从 ``DEFAULT_CONFIG`` 派生出来的。
    """

    max_active_per_agent: int   # 每本体**活跃**分身上限（挂起不占）
    max_active_global: int      # 全局活跃分身上限（跨本体合计）
    max_suspended: int          # 每本体**挂起**分身上限（另设，防无限堆积）

    def to_dict(self) -> dict[str, int]:
        return {
            "max_active_per_agent": self.max_active_per_agent,
            "max_active_global": self.max_active_global,
            "max_suspended": self.max_suspended,
        }


def _builtin_limits() -> AvatarLimits:
    """内置默认上限（**派生**自 ``config_loader.DEFAULT_CONFIG``，不另抄一份数字）.

    Raises:
        RuntimeError: 内置默认配置缺项 —— 这是代码级不变式被破坏，
            必须在 import 期就炸掉（静默回退成 0 会让**所有**分身都开不起来）。
    """
    section = _config_loader.DEFAULT_CONFIG.get(CONFIG_SECTION) or {}
    sub = section.get(CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG missing [{CONFIG_SECTION}][{CONFIG_SUBSECTION}]"
        )
    missing = [k for k in CONFIG_KEYS if sub.get(k) is None]
    if missing:
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG[{CONFIG_SECTION}][{CONFIG_SUBSECTION}] "
            f"missing keys: {missing}"
        )
    return AvatarLimits(**{k: int(sub[k]) for k in CONFIG_KEYS})


#: 内置默认（= 配置体系 Layer 0）· Built-in defaults, single source of truth.
DEFAULT_AVATAR_LIMITS: AvatarLimits = _builtin_limits()


def _limits_from_config(cfg: dict) -> AvatarLimits:
    """从一层配置里读上限（缺项 → 内置默认；**非法值 → 报错，不静默换数**）.

    为什么非法值要报错而不是回退默认：回退 = 用户写了个错数字却毫无察觉，
    实际生效的是**另一个数** —— 静默失败（本设计要消灭的那种错）。
    """
    section = cfg.get(CONFIG_SECTION) or {}
    sub = section.get(CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        return DEFAULT_AVATAR_LIMITS

    values: dict[str, int] = {}
    for key in CONFIG_KEYS:
        raw = sub.get(key)
        if raw is None:
            values[key] = getattr(DEFAULT_AVATAR_LIMITS, key)
            continue
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(
                f"config {CONFIG_SECTION}.{CONFIG_SUBSECTION}.{key} must be an int, "
                f"got {raw!r}"
            )
        if raw < 0:
            raise ValueError(
                f"config {CONFIG_SECTION}.{CONFIG_SUBSECTION}.{key} must be >= 0, "
                f"got {raw!r}"
            )
        values[key] = raw
    return AvatarLimits(**values)


def load_limits(agent: str = "") -> AvatarLimits:
    """读出生效上限 · Resolve the effective limits（**每次现读，不缓存**）.

    层级 · Layers（沿用既有配置体系，不另造）:
      - ``max_active_per_agent`` / ``max_suspended`` —— **实例层 → Profile 层**
        （``profiles/<agent>/profile.yaml`` 可覆盖，缺 Profile 文件即用实例层）
      - ``max_active_global`` —— **只在实例层**（DEFAULT_CONFIG + 可选
        defaults.yaml + shared.yaml）
        ⚠️ 理由：它是**全局**语义 —— 若能由某个 Profile 覆盖，那个 Profile
        就单方面改写了别人的上限，语义立刻错位。

    ⚠️ **不缓存**：读配置是「此刻的事实」，缓存会让「改配置即生效」变成
    「重启才生效」。文件很小，每次读不值一提。

    Raises:
        ValueError: 配置里的上限不是非负整数（报错而不是静默换数）
    """
    instance = _limits_from_config(_config_loader.load_instance_config())

    agent = (agent or "").strip()
    if not agent:
        return instance

    try:
        merged = _config_loader.load_profile_config(agent)
    except FileNotFoundError:
        # 未注册的本体（测试 / 临时 agent）→ 实例层。不是错误，但也不假装
        # 有 Profile 覆盖。
        logger.debug("avatar: no profile config for %s, using instance limits", agent)
        return instance

    profile = _limits_from_config(merged)
    return AvatarLimits(
        max_active_per_agent=profile.max_active_per_agent,
        max_active_global=instance.max_active_global,
        max_suspended=profile.max_suspended,
    )


def load_enabled(agent: str = "") -> bool:
    """读出生效的分身治理**开关**（只读查询 · 当前开关状态）· Effective toggle.

    层级 · Layers（与 :func:`load_limits` **同口径**，不另起一套）:

      - ``agent`` 为空 → **实例层**：``DEFAULT_CONFIG`` + 可选 ``defaults.yaml``
        + ``shared.yaml``
      - ``agent`` 非空 → 实例层 + ``profiles/<agent>/profile.yaml`` 覆盖

    🔴 **开关与上限的差别（别照抄 load_limits 的例外）**：``enabled`` **允许**
    Profile 层覆盖 —— 这**正是灰度**的实现方式（「要灰度就用 Profile 层按本体覆盖」，
    设计文档「功能开关规范」§三）。因此这里**没有**「全局项不得被 Profile 改写」
    那种例外。

    🔴 **默认开**：只有**显式** ``false`` 才关闭（缺失 / ``null`` 不算关闭）。
       理由 —— 开关的价值在「出事能关」，不在「平时默认藏起来」；而
       「默认关」造成的是**不可发现的缺失**（用户不知道自己缺这个功能）。

    ⚠️ **不缓存**：与 :func:`load_limits` 一致，读的是「此刻的事实」。
       但**消费方**（``flow/avatar_lifecycle.py``）按规范 §二⑤ 做到
       「**每个会话读一次**」—— 变更只对新会话生效，进行中的会话行为不变。

    Returns:
        生效的布尔值。

    Raises:
        ValueError: 开关未声明 / 值不是布尔（报错而不是静默换一个状态）
    """
    return _config_loader.load_feature_flag(FEATURE_FLAG_PATH, agent=agent)


@dataclass
class QuotaDecision:
    """额度判定结果 · The outcome of a quota judgement.

    三种结果（**没有「rejected」这一种** —— 拒绝 = 丢任务）:

      - ``applied``  —— 判定通过，动作已生效（分身已启动 / 已挂起 / 已唤醒）
      - ``deferred`` —— 额度已满：**这一次不做**，任务回队列等待（延后但**不丢**）
      - ``noop``     —— 无操作（幂等：已挂起 / 已结束）

    队列载荷 ``queue_entry`` 是给 **C3 持久队列**的：本模块只产出它，
    **不落库、不提升**（边界）。
    """

    action: str                        # acquire | suspend | resume
    outcome: str                       # applied | deferred | noop
    agent: str                         # 本体
    number: int = 0                    # 号数（acquire 成功后有值）
    reason: str = ""                   # 推迟 / 无操作的原因（applied 时为空）
    incarnation: AvatarIncarnation | None = None
    limits: AvatarLimits | None = None
    active_count: int = 0              # 该本体活跃数
    active_global: int = 0             # 全局活跃数
    suspended_count: int = 0           # 该本体挂起数
    queue_entry: dict[str, Any] = field(default_factory=dict)
    signal_id: str = ""                # 告警信号 id（写失败 = 空；信号是通知层）

    # ── 判定便捷读法 · Convenience ──

    def granted(self) -> bool:
        """动作是否已生效（``applied``）· Was the action applied?"""
        return self.outcome == OUTCOME_APPLIED

    def deferred(self) -> bool:
        """是否「延后但不丢」· Deferred (queued, never dropped)."""
        return self.outcome == OUTCOME_DEFERRED

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "outcome": self.outcome,
            "agent": self.agent,
            "number": self.number,
            "reason": self.reason,
            "granted": self.granted(),
            "deferred": self.deferred(),
            "incarnation": self.incarnation.to_dict() if self.incarnation else None,
            "limits": self.limits.to_dict() if self.limits else None,
            "active_count": self.active_count,
            "active_global": self.active_global,
            "suspended_count": self.suspended_count,
            "queue_entry": dict(self.queue_entry),
            "signal_id": self.signal_id,
        }


# ── ① 额度计数 · Quota counting ──────────────────────────────────────

#: 计数口径：**未闭合 且 状态匹配**。
#: 两个条件取合取的理由：``state`` 是生命周期真源，``ended_at`` 是「止」的时间戳；
#: 手工改过数据 / 半迁移的行只要**任一维度**显示已结束，就不该再占额度。
_OPEN_STATE_WHERE = "ended_at IS NULL AND state = ?"


def _count_open(conn: sqlite3.Connection, agent: str, state: str) -> int:
    """在**给定连接**上数某状态的分身（可能处于调用方的事务中）."""
    sql = f"SELECT COUNT(*) AS c FROM avatar_incarnations WHERE {_OPEN_STATE_WHERE}"
    params: list[Any] = [state]
    if agent:
        sql += " AND agent = ?"
        params.append(agent)
    return int(conn.execute(sql, tuple(params)).fetchone()["c"])


@dataclass(frozen=True)
class _QuotaCounts:
    """一次判定所需的三个计数（同连接内取，保证是同一时刻的快照）."""

    active_agent: int   # 该本体活跃
    active_global: int  # 跨本体活跃合计
    suspended: int      # 该本体挂起


def _counts(conn: sqlite3.Connection, agent: str) -> _QuotaCounts:
    return _QuotaCounts(
        active_agent=_count_open(conn, agent, STATE_ACTIVE),
        active_global=_count_open(conn, "", STATE_ACTIVE),
        suspended=_count_open(conn, agent, STATE_SUSPENDED),
    )


def count_active(agent: str = "") -> int:
    """**活跃**分身数（占并发额度）· Active incarnations.

    **挂起态不计入** —— 这正是「冻结不占资源」的算法体现。
    """
    _ensure_schema()
    conn = _connect()
    try:
        return _count_open(conn, (agent or "").strip(), STATE_ACTIVE)
    finally:
        conn.close()


def count_suspended(agent: str = "") -> int:
    """**挂起**分身数（不占并发额度，占挂起上限）· Suspended incarnations."""
    _ensure_schema()
    conn = _connect()
    try:
        return _count_open(conn, (agent or "").strip(), STATE_SUSPENDED)
    finally:
        conn.close()


def quota_snapshot(agent: str = "") -> dict[str, Any]:
    """额度全景（展示 / 告警 / 测试用）· A readable snapshot of the quota state."""
    agent = (agent or "").strip()
    limits = load_limits(agent)
    _ensure_schema()
    conn = _connect()
    try:
        counts = _counts(conn, agent)
    finally:
        conn.close()
    return {
        "agent": agent,
        "limits": limits.to_dict(),
        "active_count": counts.active_agent,
        "active_global": counts.active_global,
        "suspended_count": counts.suspended,
        "active_agent_remaining": max(0, limits.max_active_per_agent - counts.active_agent),
        "active_global_remaining": max(0, limits.max_active_global - counts.active_global),
        "suspended_remaining": max(0, limits.max_suspended - counts.suspended),
    }


# ── ② 告警信号 · Alert signal（写失败只记日志：信号是通知层，不是通路）──

def _defer_counts(decision: QuotaDecision) -> tuple[int, int]:
    """推迟原因对应的 (当前计数, 上限) —— 供文案与载荷使用."""
    if decision.reason == DEFER_ACTIVE_PER_AGENT:
        return decision.active_count, (decision.limits.max_active_per_agent if decision.limits else 0)
    if decision.reason == DEFER_ACTIVE_GLOBAL:
        return decision.active_global, (decision.limits.max_active_global if decision.limits else 0)
    if decision.reason == DEFER_SUSPENDED:
        return decision.suspended_count, (decision.limits.max_suspended if decision.limits else 0)
    return 0, 0


def _emit_quota_signal(decision: QuotaDecision) -> str:
    """写**共享记忆信号**告警（复用既有通路 · 与 B 类审批同一条）.

    ⚠️ 信号是**通知层**：写失败只记日志，绝不因告警失败改变判定结果
    （判定结果由返回值承担 —— 与 B 类「持久对象才是依据」同一原则）。

    Returns:
        信号 id；写失败 / 重复 → 空串。
    """
    scope = f"agent:{decision.agent}" if decision.agent else "team"
    try:
        count, limit = _defer_counts(decision)
        reason_text = _t(
            _REASON_KEYS.get(decision.reason, "avatar.reason_unknown"),
            count=count, limit=limit,
        )
        summary = _t(
            "avatar.signal_deferred",
            agent=decision.agent or "-",
            action=decision.action,
            number=decision.number,
            reason=reason_text,
        )
        body = json.dumps(
            {
                "type": PREDICATE_AVATAR_QUOTA,
                "kind": decision.action,
                "outcome": decision.outcome,
                "agent": decision.agent,
                "number": decision.number,
                "reason": decision.reason,
                "active_count": decision.active_count,
                "active_global": decision.active_global,
                "suspended_count": decision.suspended_count,
                "limits": decision.limits.to_dict() if decision.limits else {},
                "queue_entry": decision.queue_entry,
            },
            ensure_ascii=False,
        )
        # 整个构造 + 写入都在 try 里：**告警层的任何失败都不得改变判定结果**
        from ..memory.shared import DuplicateError, SharedMemoryManager

        mgr = SharedMemoryManager(_memory_db_path())
        try:
            return mgr.write(
                scope=scope,
                predicate=PREDICATE_AVATAR_QUOTA,
                object=f"{summary} | {body}",
                source_agent=decision.agent or "avatar",
            )
        except DuplicateError:
            return ""  # 同一条信号已写过 → 幂等跳过
    except Exception as exc:  # noqa: BLE001 - 告警失败不改变判定
        logger.warning("avatar quota signal write failed (%s): %s", decision.reason, exc)
        return ""


def _applied_incarnation(
    incarnation: AvatarIncarnation | None, action: str
) -> AvatarIncarnation:
    """``applied`` 分支必有实体记录 —— 没有就是代码 bug，fail loudly.

    （不用 assert：断言在 ``-O`` 下会被剥掉，那时就会静默变成
    ``None.name`` 的怪错。）
    """
    if incarnation is None:
        raise RuntimeError(f"avatar {action}: applied outcome without an incarnation record")
    return incarnation


def _finish_deferred(decision: QuotaDecision, *, emit: bool) -> QuotaDecision:
    """推迟的统一收尾：**日志 + 信号**（绝不静默，也绝不拒绝）."""
    count, limit = _defer_counts(decision)
    logger.warning(
        "Avatar deferred (%s): agent=%s number=%s %s=%s/%s -> back to queue (not dropped)",
        decision.reason, decision.agent, decision.number or "-",
        decision.reason, count, limit,
    )
    if emit:
        decision.signal_id = _emit_quota_signal(decision)
    return decision


def _queue_entry(
    kind: str,
    *,
    agent: str,
    number: int = 0,
    story_id: str = "",
    session_id: str = "",
    scope: str = SCOPE_INTERNAL,
    flute_conv_id: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """构造**队列载荷**（C3 持久队列入库用）· Build the queue payload.

    ⚠️ 只是载荷：本模块**不落队列**（那是 C3 的持久化与提升）。
    """
    return {
        "kind": kind,                    # acquire | suspend | resume
        "agent": agent,
        "number": int(number),
        "story_id": story_id or "",
        "session_id": session_id or "",
        "scope": scope or SCOPE_INTERNAL,
        "flute_conv_id": flute_conv_id or "",
        "deferred_reason": reason,
        "requested_at": _now(),
    }


# ── ③ 准入 · Admission（① 并发额度 + ② 全局上限）────────────────────

def acquire(
    agent: str,
    *,
    story_id: str = "",
    session_id: str = "",
    scope: str = SCOPE_INTERNAL,
    flute_conv_id: str = "",
    gateway_session_id: str = "",
    limits: AvatarLimits | None = None,
    emit: bool = True,
) -> QuotaDecision:
    """申请**启动**一个新分身（额度判定 + 号数分配）· Admit a new incarnation.

    判定顺序（先本后全局 —— 报错时给出**最贴近调用方**的那个原因）:
      1. 该本体活跃数 ≥ ``max_active_per_agent`` → 推迟（``active_quota_per_agent``）
      2. 全局活跃数 ≥ ``max_active_global``（跨本体合计）→ 推迟（``active_quota_global``）
      3. 否则分配号数 → ``applied``

    🔴 超限行为 = **不启动 + 回队列等待**（延后但**不丢**）:
      返回 ``QuotaDecision(outcome='deferred')``，其中 ``queue_entry`` 是
      该任务的**完整载荷**、``signal_id`` 是**告警留痕** —— 所以「它去哪了」
      一定看得见，不会静默消失。**绝不用「拒绝」实现上限。**

    原子性 · Atomicity:
      「数额度 → 分配号数」在**同一个 ``BEGIN IMMEDIATE`` 写事务**内完成
      （见 ``allocate(_conn=...)``）。否则两个并发申请会各自看到「还差一个
      空位」而双双放行 —— 额度就形同虚设。

    Args:
        agent: 本体 agent（profile id）
        story_id: 脉络 · Story
        session_id: 具现 · 现场 id（唤醒现场；**不是** ``sessions.id``）
        scope: ``internal`` | ``flute``
        flute_conv_id: 跨体系协作时的 flute conversation id
        gateway_session_id: 真实 runtime 会话 id（``sessions.id``；未知留空，不猜）
        limits: 上限（缺省 = :func:`load_limits` 现读配置）
        emit: 是否写告警信号（测试可关）

    Returns:
        ``QuotaDecision``；``applied`` 时 ``incarnation`` 有值。
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required (号数按本体分配，本体不可匿名)")
    if scope not in VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope!r} (valid: {VALID_SCOPES})")

    limits = limits or load_limits(agent)
    _ensure_schema()

    incarnation: AvatarIncarnation | None = None
    deferred: QuotaDecision | None = None
    counts = _QuotaCounts(0, 0, 0)

    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        counts = _counts(conn, agent)

        reason = ""
        if counts.active_agent >= limits.max_active_per_agent:
            reason = DEFER_ACTIVE_PER_AGENT
        elif counts.active_global >= limits.max_active_global:
            reason = DEFER_ACTIVE_GLOBAL

        if reason:
            conn.rollback()
            deferred = QuotaDecision(
                action=QUEUE_KIND_ACQUIRE,
                outcome=OUTCOME_DEFERRED,
                agent=agent,
                reason=reason,
                limits=limits,
                active_count=counts.active_agent,
                active_global=counts.active_global,
                suspended_count=counts.suspended,
                queue_entry=_queue_entry(
                    QUEUE_KIND_ACQUIRE,
                    agent=agent,
                    story_id=story_id,
                    session_id=session_id,
                    scope=scope,
                    flute_conv_id=flute_conv_id,
                    reason=reason,
                ),
            )
        else:
            incarnation = allocate(
                agent,
                story_id=story_id,
                session_id=session_id,
                scope=scope,
                flute_conv_id=flute_conv_id,
                gateway_session_id=gateway_session_id,
                _conn=conn,
            )
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if deferred is not None:
        return _finish_deferred(deferred, emit=emit)

    admitted = _applied_incarnation(incarnation, QUEUE_KIND_ACQUIRE)
    logger.info(
        "Avatar admitted: %s (active=%s/%s global=%s/%s)",
        admitted.name, counts.active_agent + 1, limits.max_active_per_agent,
        counts.active_global + 1, limits.max_active_global,
    )
    return QuotaDecision(
        action=QUEUE_KIND_ACQUIRE,
        outcome=OUTCOME_APPLIED,
        agent=agent,
        number=admitted.number,
        incarnation=admitted,
        limits=limits,
        active_count=counts.active_agent + 1,
        active_global=counts.active_global + 1,
        suspended_count=counts.suspended,
    )


# ── ④ 挂起 / 唤醒 · Suspend & resume ────────────────────────────────

def suspend(
    agent: str,
    number: int,
    *,
    note: str = "",
    limits: AvatarLimits | None = None,
    emit: bool = True,
) -> QuotaDecision:
    """**挂起**一个活跃分身（挂起 = 一条记录，不是一个活着的进程）.

    为什么挂起不占并发额度（附录 C.3 ①）:
      这是核心特色「**冻结不占资源**」的直接推论。若挂起也占额度，
      3 个挂起就把额度占满 → **死锁**（挂着等审批，审批又在等额度）。

    但「不占额度」不能退化成「无上限」（C.3 ②）→ **挂起另设上限**：

      - 未超限 → ``applied``（``state=suspended``，立即让出并发额度）
      - 已超限 → ``deferred``：**该任务不进入挂起态，回队列等待**
        （延后但**不丢**）+ 写信号告警。
        ⚠️ 此时**记录保持原样**（本函数只做额度判断）—— 把任务放回队列是
        C3 的持久化动作；本函数通过 ``queue_entry`` 把「该排队」告诉调用方。
        🚫 绝不用「拒绝」实现上限：拒绝 = 丢任务。

    记录状态检查 · State checks:
      - 记录不存在 → ``ValueError``（调用方 bug，fail loudly）
      - 已结束 → ``noop``（``released``）
      - 已挂起 → ``noop``（``already_suspended``，幂等）

    Args:
        agent: 本体 agent
        number: 号数
        note: 人类可读的挂起缘由（进日志 / 信号载荷；**不落库** ——
            缘由的权威位置在审批对象或 Story 上，本表不重复存）
        limits: 上限（缺省 = 现读配置）
        emit: 是否写告警信号

    Returns:
        ``QuotaDecision``
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required")
    if isinstance(number, bool) or not isinstance(number, int):
        raise ValueError(f"number must be an int, got {number!r}")

    limits = limits or load_limits(agent)
    _ensure_schema()

    outcome = OUTCOME_APPLIED
    noop_reason = ""
    deferred: QuotaDecision | None = None
    counts = _QuotaCounts(0, 0, 0)
    incarnation: AvatarIncarnation | None = None

    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
            (agent, int(number)),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise ValueError(f"avatar not found: agent={agent!r} number={number!r}")
        current = _row_to_avatar(row)
        # 先取计数：**noop 分支也要报真实计数**（判定结果里报 0/0 会误导调用方）
        counts = _counts(conn, agent)

        if not current.is_open():
            conn.rollback()
            outcome, noop_reason = OUTCOME_NOOP, STATE_RELEASED
        elif current.state == STATE_SUSPENDED:
            conn.rollback()
            outcome, noop_reason = OUTCOME_NOOP, STATE_SUSPENDED
        else:
            if counts.suspended >= limits.max_suspended:
                conn.rollback()
                deferred = QuotaDecision(
                    action=QUEUE_KIND_SUSPEND,
                    outcome=OUTCOME_DEFERRED,
                    agent=agent,
                    number=int(number),
                    reason=DEFER_SUSPENDED,
                    incarnation=current,
                    limits=limits,
                    active_count=counts.active_agent,
                    active_global=counts.active_global,
                    suspended_count=counts.suspended,
                    queue_entry=_queue_entry(
                        QUEUE_KIND_SUSPEND,
                        agent=agent,
                        number=int(number),
                        story_id=current.story_id,
                        session_id=current.session_id,
                        scope=current.scope,
                        flute_conv_id=current.flute_conv_id,
                        reason=DEFER_SUSPENDED,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE avatar_incarnations SET state = ? "
                    "WHERE agent = ? AND number = ? AND ended_at IS NULL",
                    (STATE_SUSPENDED, agent, int(number)),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
                    (agent, int(number)),
                ).fetchone()
                incarnation = _row_to_avatar(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if deferred is not None:
        return _finish_deferred(deferred, emit=emit)

    if outcome == OUTCOME_NOOP:
        logger.info(
            "Avatar suspend skipped (%s): agent=%s number=%s", noop_reason, agent, number,
        )
        return QuotaDecision(
            action=QUEUE_KIND_SUSPEND,
            outcome=OUTCOME_NOOP,
            agent=agent,
            number=int(number),
            reason=noop_reason,
            incarnation=incarnation,
            limits=limits,
            active_count=counts.active_agent,
            active_global=counts.active_global,
            suspended_count=counts.suspended,
        )

    suspended = _applied_incarnation(incarnation, QUEUE_KIND_SUSPEND)
    logger.info(
        "Avatar suspended: %s (agent=%s number=%s note=%s) — slot freed, %s/%s suspended",
        suspended.name, agent, number, note or "-",
        counts.suspended + 1, limits.max_suspended,
    )
    return QuotaDecision(
        action=QUEUE_KIND_SUSPEND,
        outcome=OUTCOME_APPLIED,
        agent=agent,
        number=int(number),
        incarnation=suspended,
        limits=limits,
        active_count=counts.active_agent - 1,
        active_global=counts.active_global - 1,
        suspended_count=counts.suspended + 1,
    )


def resume(
    agent: str,
    number: int,
    *,
    limits: AvatarLimits | None = None,
    emit: bool = True,
) -> QuotaDecision:
    """**唤醒**一个挂起分身（挂起 → 活跃）· Resume a suspended incarnation.

    🔴 唤醒**必须重新过额度**：挂起不占额度，所以「唤醒」本质上是**一次新的准入**。
    若跳过这一步，唤醒 N 个挂起分身就能把活跃数顶到 N —— 上限立刻变成摆设。
    额度已满 → ``deferred``：任务**留在挂起态**等空槽（延后但不丢）+ 告警。

    记录状态检查 · State checks:
      - 记录不存在 → ``ValueError``
      - 已结束 → ``noop``（``released``）
      - 本就活跃 → ``noop``（``active``，幂等 —— 调用方无须先查状态）

    Returns:
        ``QuotaDecision``
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required")
    if isinstance(number, bool) or not isinstance(number, int):
        raise ValueError(f"number must be an int, got {number!r}")

    limits = limits or load_limits(agent)
    _ensure_schema()

    outcome = OUTCOME_APPLIED
    noop_reason = ""
    deferred: QuotaDecision | None = None
    counts = _QuotaCounts(0, 0, 0)
    incarnation: AvatarIncarnation | None = None

    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
            (agent, int(number)),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise ValueError(f"avatar not found: agent={agent!r} number={number!r}")
        current = _row_to_avatar(row)
        # 先取计数：**noop 分支也要报真实计数**（判定结果里报 0/0 会误导调用方）
        counts = _counts(conn, agent)

        if not current.is_open():
            conn.rollback()
            outcome, noop_reason = OUTCOME_NOOP, STATE_RELEASED
        elif current.state == STATE_ACTIVE:
            conn.rollback()
            outcome, noop_reason = OUTCOME_NOOP, STATE_ACTIVE
        else:
            reason = ""
            if counts.active_agent >= limits.max_active_per_agent:
                reason = DEFER_ACTIVE_PER_AGENT
            elif counts.active_global >= limits.max_active_global:
                reason = DEFER_ACTIVE_GLOBAL

            if reason:
                conn.rollback()
                deferred = QuotaDecision(
                    action=QUEUE_KIND_RESUME,
                    outcome=OUTCOME_DEFERRED,
                    agent=agent,
                    number=int(number),
                    reason=reason,
                    incarnation=current,
                    limits=limits,
                    active_count=counts.active_agent,
                    active_global=counts.active_global,
                    suspended_count=counts.suspended,
                    queue_entry=_queue_entry(
                        QUEUE_KIND_RESUME,
                        agent=agent,
                        number=int(number),
                        story_id=current.story_id,
                        session_id=current.session_id,
                        scope=current.scope,
                        flute_conv_id=current.flute_conv_id,
                        reason=reason,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE avatar_incarnations SET state = ? "
                    "WHERE agent = ? AND number = ? AND ended_at IS NULL",
                    (STATE_ACTIVE, agent, int(number)),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM avatar_incarnations WHERE agent = ? AND number = ?",
                    (agent, int(number)),
                ).fetchone()
                incarnation = _row_to_avatar(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if deferred is not None:
        return _finish_deferred(deferred, emit=emit)

    if outcome == OUTCOME_NOOP:
        logger.info(
            "Avatar resume skipped (%s): agent=%s number=%s", noop_reason, agent, number,
        )
        return QuotaDecision(
            action=QUEUE_KIND_RESUME,
            outcome=OUTCOME_NOOP,
            agent=agent,
            number=int(number),
            reason=noop_reason,
            incarnation=incarnation,
            limits=limits,
            active_count=counts.active_agent,
            active_global=counts.active_global,
            suspended_count=counts.suspended,
        )

    resumed = _applied_incarnation(incarnation, QUEUE_KIND_RESUME)
    logger.info(
        "Avatar resumed: %s (agent=%s number=%s) — active %s/%s",
        resumed.name, agent, number,
        counts.active_agent + 1, limits.max_active_per_agent,
    )
    return QuotaDecision(
        action=QUEUE_KIND_RESUME,
        outcome=OUTCOME_APPLIED,
        agent=agent,
        number=int(number),
        incarnation=resumed,
        limits=limits,
        active_count=counts.active_agent + 1,
        active_global=counts.active_global + 1,
        suspended_count=counts.suspended - 1,
    )


# ── i18n · 复用既有 LocaleManager（不硬编码双语）─────────────────────

_locales = None  # type: ignore  # 默认 env SHEPHERD_LANGUAGE；Gateway 用 set_locale 对齐


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    from ..locales import LocaleManager

    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    """取本地化文案（失败回退 key，**绝不因 i18n 阻断额度判定**）."""
    global _locales
    try:
        if _locales is None:
            from ..locales import LocaleManager

            _locales = LocaleManager()
        return _locales.t(key, **kwargs)
    except Exception:  # noqa: BLE001
        return key
