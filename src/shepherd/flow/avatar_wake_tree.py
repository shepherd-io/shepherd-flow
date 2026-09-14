"""唤醒源树上限 —— 深度 / 宽度 / 轮次（D6）· Wake-tree limits.

依据 · Design:
  ``设计文档「具现线程模型」`` §四
    —— 「**每个具现都有唯一的「唤醒源」⇒ 唤醒源构成一棵树**。
        这棵树就是**溯源链**，也是**审计的骨架**。」
        （「这条 Story 谁负责归档？」「这次执行是谁授意的？」都靠它）
  ``设计文档「具现术语表」`` §12 —— 「**仍需上限**（深度 / 宽度 / 轮次），
        否则会被滥用。」
  ``设计文档「具现线程模型」`` §三 **D6** + 用户 2026-09-13 决定：
        「**需要上限，不然会被滥用**」
  ``设计文档「具现线程模型」`` §二 —— 轮次模型（**一轮 = 一次唤醒**）

── 为什么这棵树需要上限 ────────────────────────────────────────────

  唤醒源树**本身**是审计骨架（好东西），但**没有上限 ⇒ 会被滥用**：
  定时唤醒 A → A 委派 B → B 转 C → … 无限委派 / 无限嵌套。
  ⇒ 上限不是「防坏人的补丁」，它是「**让这棵树一直可读**」的前提：
    一棵没有边界的树，等于没有溯源链。

── 三个维度拦的是三种**不同的**滥用（缺一不可）──────────────────────

  =========  ==================  ==========================================
   维度        拦什么              不设它的后果
  =========  ==================  ==========================================
   深度        链式递归            A→B→C→D→… 无限层：单条链永不终止
   宽度        扇出爆炸            一个具现一次唤醒 N 个，每个又唤醒 N 个
   轮次        总量失控            深度×宽度都合法，但整棵树的总唤醒次数无界
  =========  ==================  ==========================================

  - 只设深度（宽 3 × 深 5）⇒ 单棵树仍能放下 364 个具现 —— **深度形同虚设**
  - 只设轮次 ⇒ 拦得住总量，却拦不住「一条 100 层的链条」
    （不可审计、无法人工追踪 —— 审计骨架的全部意义正在于此）
  ⇒ **三个维度互补**，缺一个都拦不住「无限委派 / 无限嵌套」。

── 阈值 · Thresholds（可配置，不硬编码）──────────────────────────────

  沿用 C2 ``AvatarLimits`` **同一模式**：
    - 内置默认只写在 ``config_loader.DEFAULT_CONFIG``（**单一真源**），
      本模块代码里不得再抄一份（``DEFAULT_WAKE_TREE_LIMITS`` 由它派生）
    - 改配置**即生效**（现读，不缓存）—— 与 ``avatar.load_limits`` 同口径
    - 非法值 → **报错，不静默换数**（回退默认 = 用户写错数字却毫无察觉）

  ⚠️ 只在**实例层**生效（``defaults.yaml`` / ``shared.yaml``），**不随 Profile 覆盖** ——
     理由与 ``max_active_global`` 同源：这是**结构护栏**；若某个 Profile 能改写它，
     那个本体就等于给自己单方面放宽了递归上限（**自我授权**）。

  ⚠️ 下界是 **1**（不是 0）：深度/轮次的下限 0 意味着「拒绝树根」——
     定时任务与委派入口会**全线拒绝** ⇒ 业务静默停摆（正是本设计最恨的那类失败）。

── 超限行为：**明确拒绝 + 可查**（绝不静默）──────────────────────────

  🔴 与 C2 额度超限**行为不同**，两者别混：

    - C2 额度超限 → **绝不能拒绝**（拒绝 = 丢任务）→ **排队等空槽**（延后但不丢）
    - 树上限超限 → **必须明确拒绝**（拒绝正是护栏的目的）→ **留证 + 报错**

    这两条不对立：额度是「**资源不够**」（等一会儿就有），
    树上限是「**结构越界**」（再多资源也不该做）。

  🔴 而「拒绝」**不等于**「静默丢弃」（与 C3「没有 rejected」同源：
     **不允许存在「悬着不动」的状态**）—— 拒绝必须是一个**被记录下来的动作**：

      ① 返回明确失败（``WakeResult.outcome == refused`` + ``WakeResult.refusal``）
      ② 落库留证（``avatar_wake_refusals`` 表 · 经 :func:`list_refusals` 可查）
      ③ 记 ERROR 日志（运维不必查库就能看见）

  ⚠️ 拒绝时**连现场 id 都不给**（``WakeResult.session_id == ""``）——
     现场 id 是「**这次唤醒专属的执行现场**」；拒绝 = 这次唤醒不存在，
     给了现场就等于给了「照跑不误」的机会（详见 ``avatar_wake.wake``）。

── 记录形态：两张表，各回答一个问题 ──────────────────────────────────

  - ``avatar_wake_tree``      —— **树上的节点**（一次成功产生的具现占一行）：
    ``scene_id / parent_scene_id / root_scene_id / depth`` ⇒ 回答「谁授意的」
  - ``avatar_wake_refusals``  —— **被拒绝的唤醒**（**不是树上的节点**）：
    回答「哪里越界了」

  🔴 为什么被拒绝的唤醒**单独一张表**：它**不在树上**（那个具现从未存在）。
     若挤进 ``avatar_wake_tree``，所有按 ``root_scene_id`` 的计数（= 轮次）
     都会把「不存在的节点」算进去 ⇒ 度量被污染。**两件事，两张表。**

  ⚠️ 两张表都落在 **flow.db**（与 C1/C2/C3 的 ``avatar_incarnations`` /
     ``avatar_queue`` 同一个库）—— 沿用「flow.db 表不走版本化迁移、
     ``ensure_schema()`` 幂等自愈」的既有约定（``flow/db.py`` 模块注释）。

── 边界 · Boundary ─────────────────────────────────────────────────

  - 本模块**只做**树的读/写/判定；**不产生具现**（那是 ``avatar_wake.wake`` +
    C4 ``on_session_start`` 的事），**不改 C1/C2/C3 一行**。
  - 树表**不参与额度判定**（额度是 C2 的事，两者正交）。
  - 本模块**不删行**：树是审计记录，「用完即弃」的是号数，不是审计。

── 已知边界（诚实）· Known limits ───────────────────────────────────

  ⚠️ **并发窗口**：判定是「先读度量 → 再登记」，两者不在同一个写事务里。
     同一父具现**并发**唤醒两个子具现时，理论上可以双双通过宽度检查。
     为什么这是**可接受**的：
       - 公理 A1（**单上下文单线程**）⇒ **一个具现不可能同时唤醒两个孩子**
         （同一个 parent 的并发扇出在模型上就不存在）
       - 跨父并发只可能让「轮次」轻微超发 1 —— 而这是**护栏**，
         不是硬额度：硬额度（并发活跃数）由 C2 的 ``BEGIN IMMEDIATE`` 严格把关
       ⇒ 若将来 A1 被推翻，这里必须升级成「判定 + 登记」同事务。
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .. import config_loader as _config_loader
from . import avatar as _avatar
from . import db as _flow_db

logger = logging.getLogger(__name__)

__all__ = [
    "CONFIG_TREE_KEYS",
    "WAKE_TREE_TABLE",
    "WAKE_REFUSAL_TABLE",
    "TREE_DEPTH",
    "TREE_WIDTH",
    "TREE_ROUNDS",
    "OUTCOME_REFUSED",
    "REFUSE_TREE_DEPTH",
    "REFUSE_TREE_WIDTH",
    "REFUSE_TREE_ROUNDS",
    "WakeTreeLimits",
    "DEFAULT_WAKE_TREE_LIMITS",
    "WakeTreeMetrics",
    "WakeTreePosition",
    "WakeRefusal",
    "load_wake_tree_limits",
    "effective_wake_tree_limits",
    "tree_metrics",
    "admit",
    "record_position",
    "list_tree",
    "wake_chain",
    "list_refusals",
]


# ── 常量 · Constants ─────────────────────────────────────────────────

#: 配置键（唯一真源 = ``config_loader.DEFAULT_CONFIG`` 的
#: ``[flow][avatar]`` 段 —— 与 C2 上限**同一段**，因为它们是同一类东西：
#: 「具现治理的数字」）
CONFIG_TREE_KEYS: tuple[str, ...] = (
    "max_wake_tree_depth",
    "max_wake_tree_width",
    "max_wake_tree_rounds",
)

#: 配置键 → 数据类字段（一一对应；改名时两处必须同时改）
_TREE_FIELD_BY_KEY: dict[str, str] = {
    "max_wake_tree_depth": "max_depth",
    "max_wake_tree_width": "max_width",
    "max_wake_tree_rounds": "max_rounds",
}

#: 表名 · Tables
WAKE_TREE_TABLE = "avatar_wake_tree"           # 树上的节点（= 溯源链）
WAKE_REFUSAL_TABLE = "avatar_wake_refusals"    # 被拒绝的唤醒（**不在树上**）

#: 维度名（人类可读；进日志与拒绝载荷）
TREE_DEPTH = "depth"
TREE_WIDTH = "width"
TREE_ROUNDS = "rounds"

#: 拒绝原因取值（进 ``WakeResult.outcome`` 与拒绝记录）
OUTCOME_REFUSED = "refused"
REFUSE_TREE_DEPTH = "wake_tree_depth"
REFUSE_TREE_WIDTH = "wake_tree_width"
REFUSE_TREE_ROUNDS = "wake_tree_rounds"

#: 拒绝原因 → 维度（文案与载荷共用；**不另造一套枚举**）
_DIMENSION_BY_REASON: dict[str, str] = {
    REFUSE_TREE_DEPTH: TREE_DEPTH,
    REFUSE_TREE_WIDTH: TREE_WIDTH,
    REFUSE_TREE_ROUNDS: TREE_ROUNDS,
}

#: 维度 → 中文说明（日志 / 载荷用；**不依赖 i18n 文件**，缺失即回退维度名）
_DIMENSION_TEXT: dict[str, str] = {
    TREE_DEPTH: "链式递归（唤醒链有多长）",
    TREE_WIDTH: "扇出爆炸（一个具现一次唤醒几个）",
    TREE_ROUNDS: "总量失控（整棵树一共唤醒几次）",
}

#: 沿唤醒源上溯的最大跳数（防数据损坏造成的死循环；正常链远小于它）
_CHAIN_MAX_HOPS = 64


# ── 上限 · Limits ────────────────────────────────────────────────────

@dataclass(frozen=True)
class WakeTreeLimits:
    """唤醒源树上限三元组 · Wake-tree limit triple.

    🔴 **数字可以拍，行为不能拍**（与 ``AvatarLimits`` 同一条纪律）：
       这里只有「数字」；「超限怎么办」写在 :func:`admit` 里
       （= **明确拒绝 + 留证**，见模块注释）。

    三个维度的口径（务必分清 —— 名字相近，语义互不相同）:

      - ``max_depth``  —— 从树根算起**最多几层**（树根 = 第 1 层）
      - ``max_width``  —— 一个具现**最多能唤醒几个**子具现（直接子节点数；扇出）
      - ``max_rounds`` —— 整棵树**一共允许几次唤醒**（= v1.7「一轮 = 一次唤醒」）

    来源永远是配置（``config_loader``），**代码里不得再抄一份默认**。
    """

    max_depth: int
    max_width: int
    max_rounds: int

    def to_dict(self) -> dict[str, int]:
        return {
            "max_depth": self.max_depth,
            "max_width": self.max_width,
            "max_rounds": self.max_rounds,
        }


def _builtin_limits() -> WakeTreeLimits:
    """内置默认上限（**派生**自 ``config_loader.DEFAULT_CONFIG``，不另抄一份数字）.

    Raises:
        RuntimeError: 内置默认配置缺项 —— 代码级不变式被破坏，必须在 import 期炸掉。
            （静默回退成 0 会让**所有**唤醒被拒绝 —— 那是全线停摆。）
    """
    section = _config_loader.DEFAULT_CONFIG.get(_avatar.CONFIG_SECTION) or {}
    sub = section.get(_avatar.CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG missing "
            f"[{_avatar.CONFIG_SECTION}][{_avatar.CONFIG_SUBSECTION}]"
        )
    missing = [k for k in CONFIG_TREE_KEYS if sub.get(k) is None]
    if missing:
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG[{_avatar.CONFIG_SECTION}]"
            f"[{_avatar.CONFIG_SUBSECTION}] missing keys: {missing}"
        )
    return WakeTreeLimits(
        **{_TREE_FIELD_BY_KEY[k]: int(sub[k]) for k in CONFIG_TREE_KEYS}
    )


#: 内置默认（= 配置体系 Layer 0）· Built-in defaults, single source of truth.
DEFAULT_WAKE_TREE_LIMITS: WakeTreeLimits = _builtin_limits()


def _limits_from_config(cfg: dict) -> WakeTreeLimits:
    """从一层配置里读上限（缺项 → 内置默认；**非法值 → 报错，不静默换数**）.

    为什么非法值要报错而不是回退默认：回退 = 用户写了个错数字却毫无察觉，
    实际生效的是**另一个数** —— 静默失败（本设计要消灭的那种错）。

    Raises:
        ValueError: 不是整数 / 小于 1（0 与负数都是「拒绝树根」⇒ 全线停摆）
    """
    section = cfg.get(_avatar.CONFIG_SECTION) or {}
    sub = section.get(_avatar.CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        return DEFAULT_WAKE_TREE_LIMITS

    values: dict[str, int] = {}
    for key, field_name in _TREE_FIELD_BY_KEY.items():
        raw = sub.get(key)
        if raw is None:
            values[field_name] = getattr(DEFAULT_WAKE_TREE_LIMITS, field_name)
            continue
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(
                f"config {_avatar.CONFIG_SECTION}.{_avatar.CONFIG_SUBSECTION}.{key} "
                f"must be an int, got {raw!r}"
            )
        if raw < 1:
            raise ValueError(
                f"config {_avatar.CONFIG_SECTION}.{_avatar.CONFIG_SUBSECTION}.{key} "
                f"must be >= 1, got {raw!r}（0 / 负数 = 拒绝树根 ⇒ 定时与委派全线停摆）"
            )
        values[field_name] = raw
    return WakeTreeLimits(**values)


def load_wake_tree_limits() -> WakeTreeLimits:
    """读出生效的唤醒源树上限 · Resolve the effective wake-tree limits.

    层级 · Layers（**只有实例层**，与 ``avatar.load_limits`` 的例外同源）:
      ``DEFAULT_CONFIG`` → 可选 ``defaults.yaml`` → ``shared.yaml``

    🔴 **不随 Profile 层覆盖**：这是**结构护栏**；若某个本体能用 Profile 改写它，
       那个本体就单方面放宽了递归上限（**自我授权**）—— 与 ``max_active_global``
       不得被 Profile 覆盖是同一个理由。

    ⚠️ **不缓存**：读配置是「此刻的事实」，缓存会让「改配置即生效」变成
       「重启才生效」。文件很小，每次读不值一提。

    Raises:
        ValueError: 配置里的上限不是 ≥1 的整数（报错而不是静默换数）
    """
    return _limits_from_config(_config_loader.load_instance_config())


def effective_wake_tree_limits() -> WakeTreeLimits:
    """读出上限但**永不抛**（供唤醒热路径用）· Never-raising variant.

    🔴 配置写错时的取向：**按内置默认继续 + 记 ERROR**（fail-open，但**绝不静默**）。

       理由与 ``avatar_lifecycle.read_toggle`` 同一条纪律：治理层的配置错误
       **不得变成业务中断** —— 若配置错误 ⇒ 全部拒绝，那 cron 定时任务会
       因为一个无关的 YAML 笔误**静默不跑**，而那是最坏的一类失败。
       所以：**放行**，但日志里必须看得见（运维能立刻发现并修正）。

    Returns:
        生效上限；读配置失败 → :data:`DEFAULT_WAKE_TREE_LIMITS` + ERROR 日志。
    """
    try:
        return load_wake_tree_limits()
    except Exception as exc:  # noqa: BLE001 - 配置错误不阻断唤醒，但必须喊出来
        logger.error(
            "唤醒源树：上限配置读不出（%s）→ 按内置默认 %s 继续（请修正配置）· "
            "wake-tree limits unreadable, falling back to built-in defaults",
            exc, DEFAULT_WAKE_TREE_LIMITS.to_dict(),
        )
        return DEFAULT_WAKE_TREE_LIMITS


# ── 载荷结构 · Payloads ──────────────────────────────────────────────

@dataclass(frozen=True)
class WakeTreeMetrics:
    """树上某一点的**现状读数**（本次唤醒**之前**的观测）· Tree metrics snapshot.

    字段口径（:func:`tree_metrics` 的返回）:

      - ``parent_known``  —— 父具现在**树上**吗（``False`` = 本次唤醒是**树根**）
      - ``parent_depth``  —— 父的深度（``0`` = 无父 / 父不在树上）
      - ``depth``         —— **本次唤醒将处在第几层**（树根 = 1）
      - ``children``      —— 父**已有**的直接子具现数（本次**不计入**）
      - ``rounds``        —— 该树**已有**的唤醒次数（本次**不计入**）
      - ``root_scene_id`` —— 该树的锚点（树根现场 id；本次是树根时为 ``""``）
    """

    parent_known: bool = False
    parent_depth: int = 0
    depth: int = 1
    children: int = 0
    rounds: int = 0
    root_scene_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_known": self.parent_known,
            "parent_depth": self.parent_depth,
            "depth": self.depth,
            "children": self.children,
            "rounds": self.rounds,
            "root_scene_id": self.root_scene_id,
        }


@dataclass(frozen=True)
class WakeTreePosition:
    """树上的一个节点 · One node on the wake tree（一次唤醒产生的一个具现）.

    这就是「溯源链」的一环：``parent_scene_id`` → 谁唤醒的；
    ``root_scene_id`` → 这条链的锚点（中间断链也能靠它找回整棵树）。
    """

    scene_id: str
    waker: str = ""
    agent: str = ""
    source: str = ""
    story_id: str = ""
    parent_scene_id: str = ""
    root_scene_id: str = ""
    depth: int = 1
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_id": self.scene_id,
            "waker": self.waker,
            "agent": self.agent,
            "source": self.source,
            "story_id": self.story_id,
            "parent_scene_id": self.parent_scene_id,
            "root_scene_id": self.root_scene_id,
            "depth": self.depth,
            "created_at": self.created_at,
        }


@dataclass
class WakeRefusal:
    """一次**被拒绝**的唤醒 · A refused wake（超限的明确失败）.

    「拒绝」是一个**动作**，不是一种状态：它有原因、有实测值、有上限、
    有自己的落库记录 —— 因此「为什么没跑」永远问得出来（不静默）。
    """

    reason: str                      # wake_tree_depth | wake_tree_width | wake_tree_rounds
    limit: int = 0                   # 生效上限
    observed: int = 0                # 若放行会达到的值
    waker: str = ""
    agent: str = ""
    source: str = ""
    story_id: str = ""
    parent_scene_id: str = ""
    root_scene_id: str = ""
    depth: int = 0                   # 本次唤醒**本会**处在的层
    limits: WakeTreeLimits | None = None
    refused_at: str = ""

    @property
    def dimension(self) -> str:
        """超限的维度（``depth`` / ``width`` / ``rounds``）."""
        return _DIMENSION_BY_REASON.get(self.reason, self.reason)

    def explain(self) -> str:
        """人类可读的拒绝缘由（日志 / 返回值 / 上抛给调用方）."""
        what = _DIMENSION_TEXT.get(self.dimension, self.dimension)
        return (
            f"唤醒源树超限（{self.dimension}: {what}）："
            f"实测 {self.observed} > 上限 {self.limit}"
            f"；父具现 {self.parent_scene_id or '-'}；"
            f"本次唤醒被**明确拒绝**（未产生任何具现；留证见 "
            f"{WAKE_REFUSAL_TABLE} / :func:`list_refusals`）"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "dimension": self.dimension,
            "limit": self.limit,
            "observed": self.observed,
            "waker": self.waker,
            "agent": self.agent,
            "source": self.source,
            "story_id": self.story_id,
            "parent_scene_id": self.parent_scene_id,
            "root_scene_id": self.root_scene_id,
            "depth": self.depth,
            "limits": self.limits.to_dict() if self.limits else {},
            "refused_at": self.refused_at,
            "explain": self.explain(),
        }


# ── 库连接与建表 · DB plumbing ───────────────────────────────────────

#: 已建表的库路径（幂等自愈的记忆；**按路径**记 —— 单测会 monkeypatch 新库）
_ENSURED: set[str] = set()

_CREATE_TREE = f"""
CREATE TABLE IF NOT EXISTS {WAKE_TREE_TABLE} (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id        TEXT NOT NULL DEFAULT '',   -- 本次唤醒的现场 id（具现标识）
    waker           TEXT NOT NULL DEFAULT '',   -- 唤醒源（cron|delegation|thread|flute）
    agent           TEXT NOT NULL DEFAULT '',   -- 本体（号数按本体分配）
    source          TEXT NOT NULL DEFAULT '',   -- 唤醒来源的具体标识（job id / 任务 id）
    story_id        TEXT NOT NULL DEFAULT '',   -- 脉络 · Story
    parent_scene_id TEXT NOT NULL DEFAULT '',   -- 唤醒它的具现（'' = 树根）
    root_scene_id   TEXT NOT NULL DEFAULT '',   -- 树锚（= scene_id 当自己是根）
    depth           INTEGER NOT NULL DEFAULT 1, -- 从树根算起：树根 = 1
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_awt_root ON {WAKE_TREE_TABLE}(root_scene_id, id);
CREATE INDEX IF NOT EXISTS idx_awt_parent ON {WAKE_TREE_TABLE}(parent_scene_id, id);
CREATE INDEX IF NOT EXISTS idx_awt_scene ON {WAKE_TREE_TABLE}(scene_id);
"""

_CREATE_REFUSAL = f"""
CREATE TABLE IF NOT EXISTS {WAKE_REFUSAL_TABLE} (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reason          TEXT NOT NULL DEFAULT '',   -- wake_tree_depth|width|rounds
    dimension       TEXT NOT NULL DEFAULT '',   -- depth | width | rounds
    limit_value     INTEGER NOT NULL DEFAULT 0, -- 生效上限
    observed        INTEGER NOT NULL DEFAULT 0, -- 若放行会达到的值
    waker           TEXT NOT NULL DEFAULT '',
    agent           TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',
    story_id        TEXT NOT NULL DEFAULT '',
    parent_scene_id TEXT NOT NULL DEFAULT '',   -- 越界发生的位置（父具现）
    root_scene_id   TEXT NOT NULL DEFAULT '',
    depth           INTEGER NOT NULL DEFAULT 0, -- 本次唤醒**本会**处在的层
    refused_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_awr_agent ON {WAKE_REFUSAL_TABLE}(agent, id);
CREATE INDEX IF NOT EXISTS idx_awr_time ON {WAKE_REFUSAL_TABLE}(refused_at);
"""


def _db_path() -> str:
    """flow.db 路径（**运行时读** —— 测试 monkeypatch 即生效）."""
    return str(getattr(_flow_db, "DB_PATH", "") or "")


def _connect() -> sqlite3.Connection:
    """打开 flow.db（与 ``avatar._connect`` 同口径）."""
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def ensure_schema() -> bool:
    """幂等自愈：确保唤醒源树两张表就绪 · Idempotent schema self-heal.

    flow.db 的表**不走版本化迁移**（``flow/db.py`` 既有约定）：
    新库 CREATE TABLE IF NOT EXISTS，旧库同样是 no-op。

    ⚠️ 建表失败**不抛异常**（返回 ``False`` + ERROR 日志）：树是**留痕层**，
       留痕坏了不该让唤醒本身失败（与 deliver 同一条纪律：「收尾出错不得
       让业务失败再变形一次」）。但**绝不静默**。

    Returns:
        是否可用（``False`` = 这次没法留痕，调用方照常唤醒）。
    """
    path = _db_path()
    if path in _ENSURED:
        return True
    try:
        _flow_db.ensure_schema()
        conn = _connect()
        try:
            conn.executescript(_CREATE_TREE + _CREATE_REFUSAL)
            conn.commit()
        finally:
            conn.close()
        _ENSURED.add(path)
        return True
    except Exception as exc:  # noqa: BLE001 - 留痕失败不阻断唤醒
        logger.error(
            "唤醒源树：建表失败（flow.db=%s）：%s —— 本次唤醒不留痕（需人工介入）",
            path or "-", exc,
        )
        return False


def _now() -> str:
    """本地时间字符串（与 ``avatar._now`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── 度量与判定 · Metrics & admission ─────────────────────────────────

def _row_node(row: sqlite3.Row) -> WakeTreePosition:
    return WakeTreePosition(
        scene_id=row["scene_id"] or "",
        waker=row["waker"] or "",
        agent=row["agent"] or "",
        source=row["source"] or "",
        story_id=row["story_id"] or "",
        parent_scene_id=row["parent_scene_id"] or "",
        root_scene_id=row["root_scene_id"] or "",
        depth=int(row["depth"] or 1),
        created_at=row["created_at"] or "",
    )


def tree_metrics(parent_scene_id: str = "") -> WakeTreeMetrics:
    """读**本次唤醒之前**的树现状 · Read the tree as it stands before this wake.

    口径（与 :class:`WakeTreeMetrics` 字段一一对应）:

      - 无父 / **父不在树上**（例如唤醒源是本体、是外部系统）⇒ 本次唤醒是**树根**：
        ``parent_known=False, depth=1, children=0, rounds=0``
        ⚠️ 「父不在树上」不等于「没有父」—— 父现场 id 仍会被**原样记下**（审计），
           只是它的**代际从本次重新开始**（新树的锚点 = 本次现场）。
           依据：树上限针对的是「**系统自我调度**」的递归（术语表 §7：人类通道
           不在唤醒源里）；由本体/外部发起的那一次，本身就是一棵新树的根。
      - 父在树上 ⇒ ``depth = 父深度 + 1``；``children`` = 父的直接子数；
        ``rounds`` = 该树已有节点数（= v1.7「一轮 = 一次唤醒」）

    ⚠️ 读库失败 ⇒ 返回「**无父**」读数（fail-open，**不静默**：记 ERROR）——
       与 :func:`effective_wake_tree_limits` 同一条纪律：护栏读不到，
       不能让定时任务停摆；但必须看得见。
    """
    parent = (parent_scene_id or "").strip()
    if not parent or not ensure_schema():
        return WakeTreeMetrics()
    try:
        conn = _connect()
        try:
            row = conn.execute(
                f"SELECT root_scene_id, depth FROM {WAKE_TREE_TABLE} "
                "WHERE scene_id = ? ORDER BY id DESC LIMIT 1",
                (parent,),
            ).fetchone()
            if row is None:
                return WakeTreeMetrics()
            root = row["root_scene_id"] or parent
            children = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM {WAKE_TREE_TABLE} "
                    "WHERE parent_scene_id = ?",
                    (parent,),
                ).fetchone()["c"]
            )
            rounds = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM {WAKE_TREE_TABLE} "
                    "WHERE root_scene_id = ?",
                    (root,),
                ).fetchone()["c"]
            )
            depth = int(row["depth"] or 1)
            return WakeTreeMetrics(
                parent_known=True,
                parent_depth=depth,
                depth=depth + 1,
                children=children,
                rounds=rounds,
                root_scene_id=root,
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 读数失败不阻断唤醒
        logger.error(
            "唤醒源树：读树失败（parent=%s）：%s —— 按「无父」处理（本次按树根计）",
            parent, exc,
        )
        return WakeTreeMetrics()


def _refusal_for(
    metrics: WakeTreeMetrics, limits: WakeTreeLimits
) -> tuple[str, int, int] | None:
    """三维护栏判定（**纯函数**，便于单测）· Pure limit check.

    判定顺序：**深度 → 宽度 → 轮次**（与「先本后全局」同一取向：
    报出**最贴近调用方**的那个越界）。

    Returns:
        ``(reason, limit, observed)``；未越界 → ``None``。
    """
    if metrics.depth > limits.max_depth:
        return REFUSE_TREE_DEPTH, limits.max_depth, metrics.depth
    if metrics.parent_known:
        if metrics.children + 1 > limits.max_width:
            return REFUSE_TREE_WIDTH, limits.max_width, metrics.children + 1
        if metrics.rounds + 1 > limits.max_rounds:
            return REFUSE_TREE_ROUNDS, limits.max_rounds, metrics.rounds + 1
    return None


def admit(
    *,
    waker: str,
    agent: str,
    source: str = "",
    story_id: str = "",
    parent_scene_id: str = "",
    limits: WakeTreeLimits | None = None,
) -> WakeRefusal | None:
    """**准入判定**：这次唤醒在树上还放得下吗 · Admit one wake into the tree.

    🔴 超限 = **明确拒绝 + 留证**（不是排队、不是静默丢弃）：

      1. 记 ERROR 日志（运维不必查库）
      2. 落一行 ``avatar_wake_refusals``（经 :func:`list_refusals` 可查）
      3. 返回 :class:`WakeRefusal` 给调用方 —— 调用方**必须**据此放弃这次唤醒

    ⚠️ 本函数**只判定与留证**，不产生任何具现（现场 id 由调用方在放行后生成）。

    Args:
        waker: 唤醒源（``cron`` / ``delegation`` / ``thread`` / ``flute``）
        agent: 本体 agent（profile id）
        source: 唤醒来源的具体标识（job id / 任务 id），只进审计
        story_id: 脉络 · Story
        parent_scene_id: 唤醒它的**具现现场 id**（``""`` = 树根）
        limits: 上限（缺省 = :func:`effective_wake_tree_limits`；测试注入用）

    Returns:
        :class:`WakeRefusal`（越界，**已留证**）；``None`` = 放行。
        🔴 **永不抛异常**：护栏自己坏了 ⇒ **放行** + ERROR 日志（fail-open 但不静默）——
           与 ``avatar_lifecycle.read_toggle`` 同一条纪律：治理层故障不得变成业务中断
           （若判定层一坏就全线拒绝，定时任务会**静默停摆**，那是最坏的一类失败）。
    """
    try:
        limits = limits or effective_wake_tree_limits()
        metrics = tree_metrics(parent_scene_id)
        over = _refusal_for(metrics, limits)
    except Exception as exc:  # noqa: BLE001 - 护栏坏了不能让唤醒停摆
        logger.error(
            "唤醒源树：准入判定异常（agent=%s parent=%s）：%s → **放行**（需人工介入）· "
            "tree admission failed, allowing the wake",
            agent or "-", parent_scene_id or "-", exc,
        )
        return None

    if over is None:
        return None

    reason, limit, observed = over
    refusal = WakeRefusal(
        reason=reason,
        limit=int(limit),
        observed=int(observed),
        waker=waker,
        agent=agent,
        source=source,
        story_id=story_id,
        parent_scene_id=(parent_scene_id or "").strip(),
        root_scene_id=metrics.root_scene_id,
        depth=metrics.depth,
        limits=limits,
        refused_at=_now(),
    )
    # ① 日志（不静默）
    logger.error("拒绝唤醒 · wake refused: %s", refusal.explain())
    # ② 留证（可查；留证失败只记日志 —— 拒绝本身已经生效，绝不因留证失败放行）
    _record_refusal(refusal)
    return refusal


def _record_refusal(refusal: WakeRefusal) -> bool:
    """把拒绝落库 · Persist the refusal（失败只记日志，**绝不放行**）."""
    if not ensure_schema():
        logger.error(
            "唤醒源树：拒绝未能落库（表不可用）· refusal not persisted: %s",
            refusal.to_dict(),
        )
        return False
    try:
        conn = _connect()
        try:
            conn.execute(
                f"INSERT INTO {WAKE_REFUSAL_TABLE} "
                "(reason, dimension, limit_value, observed, waker, agent, source, "
                " story_id, parent_scene_id, root_scene_id, depth, refused_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    refusal.reason, refusal.dimension, int(refusal.limit),
                    int(refusal.observed), refusal.waker, refusal.agent,
                    refusal.source, refusal.story_id, refusal.parent_scene_id,
                    refusal.root_scene_id, int(refusal.depth),
                    refusal.refused_at or _now(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("唤醒源树：拒绝落库失败：%s · refusal insert failed: %s", refusal.to_dict(), exc)
        return False


# ── 登记节点 · Record a node ─────────────────────────────────────────

def record_position(
    *,
    scene_id: str,
    waker: str,
    agent: str,
    source: str = "",
    story_id: str = "",
    parent_scene_id: str = "",
    limits: WakeTreeLimits | None = None,
) -> WakeTreePosition | None:
    """把**这次唤醒**登记到树上（放行之后调用）· Record this wake on the tree.

    树位置由**父的现状**决定（同 :func:`tree_metrics` 的口径）：
    父在树上 → 继承它的锚点、深度 +1；父不在树上 / 无父 → 本次即**树根**。

    ⚠️ 登记失败**不阻断唤醒**（返回 ``None`` + ERROR 日志）：
       树是审计层，审计写不进去不该让业务停摆；但**绝不静默**。
       🔴 **永不抛异常**（含读数异常）—— 同 :func:`admit` 的 fail-open 纪律。

    Returns:
        登记的节点；失败 → ``None``。
    """
    sid = (scene_id or "").strip()
    if not sid:
        return None
    if not ensure_schema():
        return None

    try:
        metrics = tree_metrics(parent_scene_id)
        root = metrics.root_scene_id or sid
        node = WakeTreePosition(
            scene_id=sid,
            waker=waker,
            agent=agent,
            source=source,
            story_id=story_id,
            parent_scene_id=(parent_scene_id or "").strip(),
            root_scene_id=root,
            depth=metrics.depth,
            created_at=_now(),
        )
        conn = _connect()
        try:
            conn.execute(
                f"INSERT INTO {WAKE_TREE_TABLE} "
                "(scene_id, waker, agent, source, story_id, parent_scene_id, "
                " root_scene_id, depth, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    node.scene_id, node.waker, node.agent, node.source,
                    node.story_id, node.parent_scene_id, node.root_scene_id,
                    int(node.depth), node.created_at,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return node
    except Exception as exc:  # noqa: BLE001 - 留痕失败不阻断唤醒
        logger.error(
            "唤醒源树：登记失败（scene=%s parent=%s）：%s —— 唤醒照常进行，但树上缺了这一环",
            sid, parent_scene_id or "-", exc,
        )
        return None


# ── 只读查询（可查）· Read-only queries ──────────────────────────────

def list_tree(root_scene_id: str, *, limit: int = 200) -> list[WakeTreePosition]:
    """整棵树（按唤醒顺序）· The whole tree, in wake order.

    回答的是审计问题：「**这棵树长什么样**」—— 一次唤醒一条，时间序 = id 序
    （不依赖时钟，与 C3 队列同一取向）。

    Args:
        root_scene_id: 树锚（:attr:`WakeTreePosition.root_scene_id`）
        limit: 最多返回几条（**有节制地装载**，同 cron 的 CONTEXT_LOG_LIMIT 取向）
    """
    root = (root_scene_id or "").strip()
    if not root or not ensure_schema():
        return []
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM {WAKE_TREE_TABLE} WHERE root_scene_id = ? "
                "ORDER BY id ASC LIMIT ?",
                (root, max(1, int(limit))),
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("唤醒源树：list_tree 失败（root=%s）：%s", root, exc)
        return []
    return [_row_node(r) for r in rows]


def wake_chain(scene_id: str, *, limit: int = 32) -> list[WakeTreePosition]:
    """**顺着唤醒源往上走**：从自己到树根 · Walk the wake chain up to the root.

    这正是设计原文的用法（v1.4 §四）:

      > 「这次执行是**谁授意的**？」→ **顺着唤醒源往上走**

    Returns:
        从**自己**到**树根**的节点列表（``[]`` = 该现场不在树上 —— 例如本体会话、
        治理关闭期间产生的现场、或留痕失败）。
        ⚠️ 断链（中间某一环缺失）时**停在断点**而不是假装走到了根：
           审计宁可给出「链在这里断了」，也不给一条编出来的完整链。
    """
    sid = (scene_id or "").strip()
    if not sid or not ensure_schema():
        return []
    chain: list[WakeTreePosition] = []
    seen: set[str] = set()
    hops = 0
    try:
        conn = _connect()
        try:
            current = sid
            while current and hops < min(_CHAIN_MAX_HOPS, max(1, int(limit))):
                if current in seen:  # 数据损坏的自我保护（不静默：下面记警告）
                    logger.warning("唤醒源树：检测到环（scene=%s）—— 停止上溯", current)
                    break
                seen.add(current)
                row = conn.execute(
                    f"SELECT * FROM {WAKE_TREE_TABLE} WHERE scene_id = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (current,),
                ).fetchone()
                if row is None:
                    break
                node = _row_node(row)
                chain.append(node)
                current = node.parent_scene_id
                hops += 1
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("唤醒源树：wake_chain 失败（scene=%s）：%s", sid, exc)
        return chain
    return chain


def list_refusals(*, agent: str = "", limit: int = 100) -> list[WakeRefusal]:
    """**被拒绝的唤醒**（可查 · 最近的在前）· Refused wakes, newest first.

    「超限发生了什么」不需要翻日志、不需要问人 —— 这张表就是答案。
    """
    if not ensure_schema():
        return []
    sql = f"SELECT * FROM {WAKE_REFUSAL_TABLE}"
    params: tuple[Any, ...] = ()
    who = (agent or "").strip()
    if who:
        sql += " WHERE agent = ?"
        params = (who,)
    sql += " ORDER BY id DESC LIMIT ?"
    try:
        conn = _connect()
        try:
            rows = conn.execute(sql, params + (max(1, int(limit)),)).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("唤醒源树：list_refusals 失败（agent=%s）：%s", who or "-", exc)
        return []
    return [
        WakeRefusal(
            reason=r["reason"] or "",
            limit=int(r["limit_value"] or 0),
            observed=int(r["observed"] or 0),
            waker=r["waker"] or "",
            agent=r["agent"] or "",
            source=r["source"] or "",
            story_id=r["story_id"] or "",
            parent_scene_id=r["parent_scene_id"] or "",
            root_scene_id=r["root_scene_id"] or "",
            depth=int(r["depth"] or 0),
            limits=None,
            refused_at=r["refused_at"] or "",
        )
        for r in rows
    ]
