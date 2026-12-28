"""框架 SOUL 执行体 · Framework-SOUL execution bodies — 独立进程 ＋ 漏跑补执行。

刻印者 / 复盘者原本挂在**网关进程内的线程**上：网关一重启，那条线程随之消失 ——
（a）正在跑的那一轮直接丢；（b）排班时钟回到起点，间隔永远攒不满（实测：一天内
多次重启，没有一次进程活过一个周期）。本模块把两者变成**独立执行体**：一个进程、
一份人格、一条排班，网关重启与它无关。

三件事各由一个机制负责，互不混用：

  1. **人格** ← ``souls/<name>.md``（**只读**框架 SOUL，由 git 管理、用户不可编辑）。
     执行体**不读** profile 层 SOUL.md：刻印者 / 复盘者的人格必须随框架走 ——
     否则「智能体改自己的刻印人格」就等于把记忆偏见固化进人格
     （写保护见 ``security/self_guard.py``，只读入口见 ``soul_registry.py``）。
  2. **身份** ← 归属 profile（模型 / 凭据 / 技能目录由 ``cron.executor`` 的归属环境
     加载）。人格来自框架、身份来自部署，两者不混：换部署不换人格。
  3. **排班** ← 槽位落库（``execution_body_slots``）。**停机期间到点的槽位，在进程
     恢复后补跑**（有上限，见 :func:`plan_body_run`）—— 这正是进程内线程做不到的：
     线程随网关一起死，没人知道「刚才那几轮没跑」。

**可开关 · 可摘除**：``deployment.execution_bodies.<name>`` 缺省**关闭**。关闭时
本模块一行都不会被执行 —— 既不启动进程，也不改变网关内的既有路径；单独停用其中
一个执行体同样只影响它自己（两个开关互不影响）。

**只做加法**：本模块不接管、不重写任何既有实现。既有网关内路径由各自的配置开关
（``deployment.learning_review.enabled`` / ``deployment.imprint.enabled``）单独关闭；
网关侧另有 :func:`independent_body_enabled` 供既有循环自查「本职责已移交独立执行体」
（缺省关闭 ⇒ 既有行为逐字不变）。

Design: docs/design/learning-loop.md（6.3 独立执行体）
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

from ..soul_registry import framework_soul_path, read_framework_soul

logger = logging.getLogger("shepherd.process.execution_body")

# ── 执行体清单 · Built-in bodies ────────────────────────────────
# 名字 = 框架 SOUL 名 = 配置键名 = 槽位记录里的 body 字段。**同一个名字**，
# 于是「哪个人格 / 哪个开关 / 哪条排班」永远指的是同一个东西（不做映射表，
# 映射表会让三者悄悄漂移）。
BODY_IMPRINT = "imprint"
BODY_REVIEW = "review"
BODY_NAMES = (BODY_IMPRINT, BODY_REVIEW)


@dataclass(frozen=True)
class BodySpec:
    """一个执行体的**框架侧**定义（与部署无关，代码里写死）。"""

    name: str
    soul: str               # 只读框架 SOUL 名（souls/<soul>.md）
    interval_hours: float   # 默认排班间隔
    catch_up_max: int       # 一次最多补跑几个槽位
    task: str               # 每轮交给执行体的指令（人格之外的那一段）


#: 每轮任务 · Per-run task —— 人格（只读 SOUL）已声明「我是谁、铁律是什么」，
#: 这里只声明「这一轮做什么」，两者不重复。中英双语（框架开发铁律）。
_TASK_IMPRINT = (
    "本轮职责：从最近新增的会话里抽取值得长期记住的事实。\n"
    "人格与铁律见系统提示中的框架 SOUL（只读）。只输出结构化条目，不输出解释。\n\n"
    "This run: extract the facts worth remembering long-term from the newly added\n"
    "sessions. Your persona and iron rules are in the system prompt (read-only\n"
    "framework SOUL). Emit structured entries only — no commentary."
)

_TASK_REVIEW = (
    "本轮职责：对最近一段时间的多会话做一次跨会话归纳。\n"
    "人格与铁律见系统提示中的框架 SOUL（只读）。没有实质发现就明确说没有。\n\n"
    "This run: produce one cross-session review over the recent window. Your persona\n"
    "and iron rules are in the system prompt (read-only framework SOUL). If there is\n"
    "no substantive finding, say so explicitly."
)

#: 内置执行体 · Built-in bodies（框架自带的两个执行体人格，见 souls/）
BODY_SPECS: dict[str, BodySpec] = {
    BODY_IMPRINT: BodySpec(
        name=BODY_IMPRINT,
        soul=BODY_IMPRINT,
        interval_hours=6.0,
        catch_up_max=3,
        task=_TASK_IMPRINT,
    ),
    BODY_REVIEW: BodySpec(
        name=BODY_REVIEW,
        soul=BODY_REVIEW,
        interval_hours=6.0,
        catch_up_max=3,
        task=_TASK_REVIEW,
    ),
}

#: 配置块路径 · Config path —— 每个执行体一个子块，可单独开关。
CONFIG_SECTION = "execution_bodies"

#: 语言取值 · Language values（与 locales 的 zh/en 对齐）
LANGUAGES = ("zh", "en")

#: 槽位表的自愈 DDL（与 ``cron/storage.py`` / ``learning_task`` 同一模式：
#: 版本化迁移是新鲜安装的权威 schema，生产库由本函数自愈）。
SLOT_TABLE = "execution_body_slots"

#: 进程默认最长一次睡眠（秒）—— 分段睡，才能及时响应停用/停止信号。
DEFAULT_BLOCK_SECONDS = 30.0


class BodyError(RuntimeError):
    """执行体层面的明确失败 —— 绝不静默降级成「跑过了」。"""


class BodyUnknown(BodyError):
    """未知执行体名（清单里没有）。"""


class PersonaUnavailable(BodyError):
    """人格读不到 —— 无人格**不跑**（不得回退到别的身份）。"""


class IdentityUnavailable(BodyError):
    """归属 profile 不可用 —— 不得回退到调用者环境。"""


class BodyDisabled(BodyError):
    """该执行体被配置关掉（可开关 · 可摘除）。"""


# ═══════════════════════════════════════════════════════════
# 配置 · Configuration
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class BodyConfig:
    """一个执行体的**生效配置**（框架默认 ⊕ 部署覆盖）。"""

    name: str
    enabled: bool
    soul: str
    language: str
    interval_seconds: float
    catch_up_max: int
    profile: str
    task: str
    source: str = ""        # 配置来源 profile（留痕：开关是从哪读到的）

    @property
    def interval_hours(self) -> float:
        return self.interval_seconds / 3600.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "soul": self.soul,
            "language": self.language,
            "interval_hours": self.interval_hours,
            "catch_up_max": self.catch_up_max,
            "profile": self.profile,
            "source": self.source,
        }


def body_block(name: str, config: Optional[dict]) -> dict:
    """取 ``deployment.execution_bodies.<name>`` 配置块（读不到 ⇒ 空 dict）。"""
    deployment = (config or {}).get("deployment") or {}
    if not isinstance(deployment, dict):
        return {}
    section = deployment.get(CONFIG_SECTION) or {}
    if not isinstance(section, dict):
        return {}
    block = section.get(name) or {}
    return block if isinstance(block, dict) else {}


def independent_body_enabled(name: str, config: Optional[dict] = None) -> bool:
    """本职责是否已**移交独立执行体** · Has this duty moved to an independent body?

    给**网关内既有循环**用的自查钩子：``True`` ⇒ 本职责由独立进程承担，网关这一侧
    应当不跑（否则两处并行 ⇒ 状态不一致，见卡片约束）。缺省（未配 / 配错）一律
    ``False`` ⇒ 既有行为逐字不变。
    """
    return bool(body_block(name, config).get("enabled", False))


def adopted_by_independent_body(
    name: str,
    *,
    config: Optional[dict] = None,
    profile: Optional[str] = None,
) -> bool:
    """网关侧自查（自己取配置）· Gateway-side self-check.

    ``independent_body_enabled`` 要求调用方**已经**拿到配置；本函数负责把配置取来：
    ``config`` 不给 ⇒ 按 ``profile``（缺省 ``$SHEPHERD_PROFILE``）读 profile 配置。
    读不到 / 未知执行体 ⇒ ``False`` —— 缺省绝不改变既有行为（宁可不接管）。
    """
    try:
        return resolve_body(name, config=config, profile=profile).enabled
    except BodyError:
        return False


def _normalize_interval_hours(value: Any, default: float) -> float:
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return default
    return hours if hours > 0 else default


def _normalize_catch_up(value: Any, default: int) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError):
        return default
    return count if count >= 1 else 1


def resolve_body(
    name: str,
    *,
    config: Optional[dict] = None,
    profile: Optional[str] = None,
) -> BodyConfig:
    """解析一个执行体的生效配置 · Resolve one body's effective config.

    ``config`` 不给 ⇒ 按 ``profile``（缺省 ``$SHEPHERD_PROFILE``）加载 profile 配置；
    两者都没有 ⇒ 只有框架默认值、``enabled=False``（关着的执行体不需要身份）。
    """
    spec = BODY_SPECS.get(name)
    if spec is None:
        raise BodyUnknown(
            f"未知执行体 · unknown execution body: {name!r}（known: {', '.join(BODY_NAMES)}）"
        )

    source = profile or os.environ.get("SHEPHERD_PROFILE", "") or ""
    cfg = config
    if cfg is None and source:
        try:
            from ..config_loader import load_profile_config

            cfg = load_profile_config(source)
        except Exception as exc:  # noqa: BLE001 - 配置读不到不致命：按默认（关闭）处置
            logger.warning(
                "执行体配置读取失败 · cannot load config for %s: %s", source, exc
            )
            cfg = None

    block = body_block(name, cfg)
    identity = str(block.get("profile") or source or "").strip()
    language = str(block.get("language") or "zh").strip() or "zh"
    if language not in LANGUAGES:
        language = "zh"
    soul = str(block.get("soul") or spec.soul).strip() or spec.soul

    return BodyConfig(
        name=name,
        enabled=bool(block.get("enabled", False)),
        soul=soul,
        language=language,
        interval_seconds=_normalize_interval_hours(
            block.get("interval_hours"), spec.interval_hours
        )
        * 3600.0,
        catch_up_max=_normalize_catch_up(block.get("catch_up_max"), spec.catch_up_max),
        profile=identity,
        task=str(block.get("task") or spec.task),
        source=source,
    )


# ═══════════════════════════════════════════════════════════
# 人格 · Persona（只读框架 SOUL）
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Persona:
    """执行体的人格 —— **只读**框架 SOUL 的一份快照。"""

    soul: str
    language: str
    text: str
    digest: str
    path: str

    @property
    def chars(self) -> int:
        return len(self.text)


def load_persona(cfg: BodyConfig) -> Persona:
    """读执行体人格（只读框架 SOUL）· Load the read-only framework SOUL.

    ⚠️ 读不到 ⇒ 抛 :class:`PersonaUnavailable`，**不回退**到 profile 层 SOUL、
    也不用空人格硬跑：执行体失去人格 = 刻印/复盘失去判据，那比不跑更糟。
    """
    text = read_framework_soul(cfg.soul, language=cfg.language)
    if not text:
        raise PersonaUnavailable(
            f"框架 SOUL 缺失 · framework SOUL not found: souls/{cfg.soul}.md "
            f"(lang={cfg.language}) —— 无人格不跑"
        )
    path = framework_soul_path(cfg.soul, language=cfg.language) or ""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return Persona(
        soul=cfg.soul, language=cfg.language, text=text, digest=digest, path=path
    )


# ═══════════════════════════════════════════════════════════
# 身份 · Identity（归属 profile，复用 cron 的归属环境加载）
# ═══════════════════════════════════════════════════════════


@dataclass(frozen=True)
class BodyIdentity:
    """执行体的身份 —— 模型 / 凭据 / 技能目录都来自归属 profile。"""

    profile: str
    model: str
    provider: str
    home: str
    skill_dirs: list[str] = field(default_factory=list)
    credential_keys: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)
    environment: Any = None      # cron.executor.OwnerEnvironment（执行期身份作用域）

    @property
    def confirmed(self) -> bool:
        """身份是否可用（凭据可以纯环境变量提供，故不把凭据当必要条件）。"""
        return bool(self.profile)


def load_identity(cfg: BodyConfig) -> BodyIdentity:
    """按归属 profile 重建执行环境（**不回退**调用者环境）。

    复用 ``cron.executor.load_owner_environment`` —— 「以谁的身份执行」在全框架
    只有一份实现，这里不另造一套（避免两套口径各自漂移）。
    """
    if not cfg.profile:
        raise IdentityUnavailable(
            f"执行体 {cfg.name} 未声明归属 profile · no owner profile declared"
        )
    from ..cron.executor import OwnerNotFound, load_owner_environment

    try:
        env = load_owner_environment(cfg.profile)
    except OwnerNotFound as exc:
        raise IdentityUnavailable(f"归属 profile 不可用 · owner unavailable: {exc}") from exc

    model_cfg = env.config.get("model") or {}
    if isinstance(model_cfg, dict):
        model = str(model_cfg.get("default") or "")
        provider = str(model_cfg.get("provider") or "")
    else:
        model, provider = str(model_cfg or ""), ""
    if not provider:
        provider = str(env.config.get("provider") or "")

    return BodyIdentity(
        profile=env.owner,
        model=model,
        provider=provider,
        home=env.home,
        skill_dirs=list(env.skill_dirs),
        credential_keys=sorted(env.credentials),
        config=dict(env.config),
        environment=env,
    )


# ═══════════════════════════════════════════════════════════
# 排班槽位 · Durable slots（漏跑补执行的持久面）
# ═══════════════════════════════════════════════════════════

#: 排班时钟落库位置：与 ``learning_task`` 同一口径（可被环境变量隔离，
#: 测试与沙箱因此不会碰到生产库）。
RUNTIME_DB_PATH = os.path.expanduser(
    os.environ.get("SHEPHERD_RUNTIME_DB_PATH", "~/.shepherd/data/runtime.db")
)


def _runtime_db_path() -> str:
    """每次读环境变量：进程内改 ``SHEPHERD_RUNTIME_DB_PATH`` 立即生效（可隔离）。"""
    return os.path.expanduser(
        os.environ.get("SHEPHERD_RUNTIME_DB_PATH", RUNTIME_DB_PATH)
    )


def _connect() -> sqlite3.Connection:
    path = _runtime_db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def ensure_slot_schema(conn: sqlite3.Connection) -> None:
    """自愈建表 · Self-heal the slot ledger.

    ⚠️ 时间戳**显式写入**、不依赖列默认值 —— 生产库的表可能是旧形态
    （``learning_events`` 就踩过：``created_at TEXT`` 无 DEFAULT ⇒ 落 NULL）。
    """
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {SLOT_TABLE} (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            body        TEXT NOT NULL,
            profile_id  TEXT,
            slot_at     TEXT NOT NULL,
            ran_at      TEXT,
            status      TEXT,
            detail_json TEXT
        )"""
    )
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{SLOT_TABLE}_lookup "
        f"ON {SLOT_TABLE}(body, profile_id, slot_at)"
    )


def _parse_ts(value: Any) -> Optional[datetime]:
    """解析槽位时间戳（本地时间，'YYYY-MM-DD HH:MM:SS'）。"""
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _fmt_ts(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S")


def load_last_slot(body: str, profile_id: str) -> Optional[datetime]:
    """最近一次**执行过的**槽位 · Most recent executed slot（重启接着算）。"""
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001 - 读不到时钟 ⇒ 当作首次（不阻断进程）
        logger.warning("执行体时钟读取失败 · slot clock load failed: %s", exc)
        return None
    try:
        ensure_slot_schema(conn)
        row = conn.execute(
            f"SELECT MAX(slot_at) AS last FROM {SLOT_TABLE} "
            f"WHERE body = ? AND profile_id = ?",
            (body, profile_id),
        ).fetchone()
        return _parse_ts(row["last"] if row else None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("执行体时钟读取失败 · slot clock load failed: %s", exc)
        return None
    finally:
        conn.close()


def record_slot(
    body: str,
    profile_id: str,
    slot_at: datetime,
    *,
    status: str,
    detail: Optional[dict] = None,
) -> None:
    """落一次槽位记录（**先落库、再干活**的语义由调用方保证：跑完即记）。"""
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001 - 写不进去不致命（下一轮会重排）
        logger.warning("执行体槽位落库失败 · slot record failed: %s", exc)
        return
    try:
        ensure_slot_schema(conn)
        conn.execute(
            f"INSERT INTO {SLOT_TABLE}"
            f"(body, profile_id, slot_at, ran_at, status, detail_json) "
            f"VALUES (?, ?, ?, ?, ?, ?)",
            (
                body,
                profile_id,
                _fmt_ts(slot_at),
                _fmt_ts(datetime.now()),
                status,
                json.dumps(detail or {}, ensure_ascii=False)[:4000],
            ),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("执行体槽位落库失败 · slot record failed: %s", exc)
    finally:
        conn.close()


def load_slots(body: str, profile_id: str, *, limit: int = 10) -> list[dict]:
    """读最近若干槽位（只读视图，供 ``show`` / 排错用）。"""
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        logger.warning("执行体槽位读取失败 · slot list failed: %s", exc)
        return []
    try:
        ensure_slot_schema(conn)
        rows = conn.execute(
            f"SELECT slot_at, ran_at, status, detail_json FROM {SLOT_TABLE} "
            f"WHERE body = ? AND profile_id = ? ORDER BY slot_at DESC LIMIT ?",
            (body, profile_id, int(limit)),
        ).fetchall()
        out: list[dict] = []
        for row in rows:
            item = {
                "slot_at": row["slot_at"],
                "ran_at": row["ran_at"],
                "status": row["status"],
            }
            try:
                item["detail"] = json.loads(row["detail_json"] or "{}")
            except Exception:  # noqa: BLE001
                item["detail"] = {}
            out.append(item)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("执行体槽位读取失败 · slot list failed: %s", exc)
        return []
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════
# 排班判据 · Scheduling & catch-up（纯函数：不读库、不起进程）
# ═══════════════════════════════════════════════════════════

REASON_FIRST_RUN = "first-run"
REASON_ON_TIME = "on-time"
REASON_CATCH_UP = "catch-up"
REASON_IDLE = "idle"


@dataclass(frozen=True)
class BodyPlan:
    """本轮该跑哪些槽位 · What this cycle should run."""

    slots: tuple[datetime, ...]   # 本轮要跑的槽位（已按上限截断，保留**最近**的）
    due: int                      # 到点的槽位总数（截断前）
    missed: int                   # 停机期间**错过**的槽位（due - 1；仅补跑有意义）
    dropped: int                  # 因上限被放弃的槽位（留痕：不是没发生）
    next_due_at: datetime         # 下一槽位时刻（锚在网格上，不随 now 漂）
    reason: str                   # first-run / on-time / catch-up / idle

    @property
    def catching_up(self) -> bool:
        return self.reason == REASON_CATCH_UP


def plan_body_run(
    *,
    now: Optional[datetime] = None,
    interval_seconds: float,
    catch_up_max: int,
    last_slot: Optional[datetime] = None,
) -> BodyPlan:
    """排班判据 · Scheduling criterion —— 本轮该跑几轮、下一轮何时。

    三条语义（缺一条就不是「独立过程 + 漏跑补执行」）：

    1. **首次启动即跑一轮**（``first-run``）。执行体是这份职责**唯一**的承担者，
       进程刚起来就空等一个周期，等于把「刚重启」变成「又没跑」——那正是进程内
       线程的老毛病。
    2. **网格锚定**（``next_due_at = 上槽位 + n×周期``，**不是** ``now + 周期``）。
       锚在 ``now`` 上会让「晚起 1 分钟」永久顺延，节律越漂越远。
    3. **漏跑补执行**（``catch-up``）：停机期间到点的槽位在恢复后补跑，一次最多
       ``catch_up_max`` 个（保留**最近**的几个 —— 旧的复盘早已被新的覆盖），
       被放弃的数量记在 ``dropped`` 里：**没跑这件事本身要留痕**，不能静默。

    到点不足一个周期 ⇒ ``idle``（``slots`` 为空、只给出 ``next_due_at``）。
    """
    interval = max(float(interval_seconds or 0.0), 1.0)
    cap = max(int(catch_up_max or 0), 1)
    now = now or datetime.now()

    if last_slot is None:
        return BodyPlan(
            slots=(now,),
            due=1,
            missed=0,
            dropped=0,
            next_due_at=now + timedelta(seconds=interval),
            reason=REASON_FIRST_RUN,
        )

    elapsed = (now - last_slot).total_seconds()
    due = int(elapsed // interval)
    if due < 1:
        return BodyPlan(
            slots=(),
            due=0,
            missed=0,
            dropped=0,
            next_due_at=last_slot + timedelta(seconds=interval),
            reason=REASON_IDLE,
        )

    grid = [last_slot + timedelta(seconds=interval * (k + 1)) for k in range(due)]
    kept = grid[-cap:] if len(grid) > cap else grid
    return BodyPlan(
        slots=tuple(kept),
        due=due,
        missed=due - 1,
        dropped=len(grid) - len(kept),
        next_due_at=last_slot + timedelta(seconds=interval * (due + 1)),
        reason=REASON_CATCH_UP if due > 1 else REASON_ON_TIME,
    )


# ═══════════════════════════════════════════════════════════
# 驱动器 · Driver —— 「这一轮具体做什么」的可换接缝
# ═══════════════════════════════════════════════════════════


@dataclass
class BodyContext:
    """一次执行的全部输入 · Everything one body run gets."""

    config: BodyConfig
    persona: Persona
    identity: BodyIdentity
    slot_at: datetime


BodyDriver = Callable[[BodyContext], Awaitable[dict]]


def session_id_for(ctx: BodyContext) -> str:
    """本轮会话标识 · Per-slot session id —— **每次全新**，不复用任何在跑的会话。

    复用会话 = 执行体把自己的输出读回成输入（自噬）。标识里带槽位时刻，
    于是「哪一轮写了什么」在审计里可对齐。
    """
    return f"body:{ctx.config.name}:{ctx.slot_at.strftime('%Y%m%d%H%M%S')}"


async def agent_turn_driver(ctx: BodyContext) -> dict:
    """内置驱动器：用**只读人格**跑一次真 agent 轮次（无对话历史）。

    🔴 **本驱动器不是一套执行路径，而是执行内核的一个调用方**（``core.kernel``）：
    「装配 → 跑一轮 → 写产出 → 落留痕」全部在内核里，本函数只**声明参数** ——
    身份 = 框架功课（人格只读，不假借某个智能体对外说话）、触发 = 槽位
    （时钟驱动，停机期间到点的槽位可计算、可补跑）、产出 = 本函数返回的结构化结果。
    反模式判据见 ``docs/design/scheduling.md`` §1.2。

    人格落点由内核放在 ``AgentContext.system_parts`` —— 与网关装配上下文时的 Zone 1
    「你是谁」同一位置、同一机制（``context/builder.py``）。执行体不另造一套
    system prompt 拼装，避免两处人格口径漂移。
    """
    from ..core import kernel

    spec = kernel.ExecutionSpec(
        prompt=ctx.config.task,
        trigger=kernel.TriggerKind.SLOT,
        identity=kernel.IdentityKind.DUTY,
        profile=ctx.identity.profile,
        session_id=session_id_for(ctx),
        persona=ctx.persona.text,
        config=dict(ctx.identity.config or {}),
        label=f"body:{ctx.config.name}",
    )
    result = await kernel.run_execution(spec)
    return {
        "status": "ok",
        "driver": "agent-turn",
        "output": result.text[:1000],
        "chars": result.chars,
    }


#: 执行体 → 驱动器。**可换接缝**：部署可以在导入本模块后
#: ``register_driver("imprint", my_driver)`` 换掉默认实现（测试亦沿用同一接缝，
#: 于是「验的是这条路」而不是一条只有测试才走的旁路）。
DRIVERS: dict[str, BodyDriver] = {
    BODY_IMPRINT: agent_turn_driver,
    BODY_REVIEW: agent_turn_driver,
}


def register_driver(name: str, driver: BodyDriver) -> None:
    """登记 / 覆盖某个执行体的驱动器。"""
    if name not in BODY_SPECS:
        raise BodyUnknown(f"未知执行体 · unknown execution body: {name!r}")
    DRIVERS[name] = driver


def get_driver(name: str) -> BodyDriver:
    driver = DRIVERS.get(name)
    if driver is None:
        raise BodyError(f"执行体 {name} 没有驱动器 · no driver registered")
    return driver


# ═══════════════════════════════════════════════════════════
# 启动日志 · Startup wiring log（接线证据）
# ═══════════════════════════════════════════════════════════


def startup_lines(cfg: BodyConfig, *, plan: Optional[BodyPlan] = None) -> list[str]:
    """「我是谁 + 我以谁的身份 + 我什么时候跑」—— 启动时必须看得见的一行。

    这是**接线证据**：人格（框架 SOUL 名 / 语言 / 摘要 / 字数）、身份（归属 profile
    与模型）、排班（周期 / 补跑上限）三样都在这一行里，排错不必读代码。
    """
    lines = [
        f"🪶 [body] {cfg.name} 启动 · starting — "
        f"soul=souls/{cfg.soul}.md(lang={cfg.language}) "
        f"profile={cfg.profile or '(未声明)'} "
        f"interval={cfg.interval_hours:g}h catch_up_max={cfg.catch_up_max} "
        f"config_source={cfg.source or '(none)'}"
    ]
    try:
        persona = load_persona(cfg)
        lines.append(
            f"🪶 [body] {cfg.name} 人格就位 · persona ready — "
            f"sha={persona.digest} chars={persona.chars} path={persona.path}"
        )
    except PersonaUnavailable as exc:
        lines.append(f"⛔ [body] {cfg.name} 人格缺失 · persona missing — {exc}")

    try:
        identity = load_identity(cfg)
        lines.append(
            f"🪶 [body] {cfg.name} 身份就位 · identity ready — "
            f"profile={identity.profile} model={identity.model or '(未配)'} "
            f"provider={identity.provider or '(未配)'} "
            f"skills={len(identity.skill_dirs)} "
            f"credentials={len(identity.credential_keys)}"
        )
    except BodyError as exc:
        lines.append(f"⛔ [body] {cfg.name} 身份不可用 · identity unavailable — {exc}")

    if plan is not None:
        lines.append(
            f"🪶 [body] {cfg.name} 排班 · schedule — reason={plan.reason} "
            f"due={plan.due} slots={len(plan.slots)} missed={plan.missed} "
            f"dropped={plan.dropped} next_due_at={_fmt_ts(plan.next_due_at)}"
        )
    return lines


def _emit(lines: list[str]) -> None:
    """启动/排班日志走 **print**（与框架既有 `[flute] …` 一个口径）。

    理由：框架不装 logging handler ⇒ ``logger.info`` 不进 journal（实测），
    而这条日志是运维与取证要看的，必须落进 stdout/journal。
    """
    for line in lines:
        print(line, flush=True)


def cycle_lines(name: str, outcome: dict) -> list[str]:
    """一个周期的人类可读留痕 · Human-readable trace of one cycle.

    排班一行（本轮该跑几个槽位 / 欠了几轮 / 放弃了几轮）＋ **每个槽位一行**
    （成功 / 失败 / 补跑都算，含被取消）。为什么必须有：``docs/design/scheduling.md``
    §1.3 的一致性检查第 2 条 —— 「每次执行都落一次可查的留痕，且至少有一处人类可读」。
    只有槽位表、日志里一个字都没有，等于观测性缺失（§1.2 列的就是这个病）。

    长活进程（``run`` 不带 ``--once``）的每个周期都经这里留痕；``startup_lines``
    回答「我是谁、以谁的身份、多久跑一次」，本函数回答「这一轮到底跑了什么」。
    """
    lines = [
        f"🪶 [body] {name} 排班 · schedule — reason={outcome.get('reason')} "
        f"due={outcome.get('due', 0)} slots={len(outcome.get('results') or [])} "
        f"missed={outcome.get('missed', 0)} dropped={outcome.get('dropped', 0)} "
        f"next_due_at={outcome.get('next_due_at')}"
    ]
    for result in outcome.get("results") or []:
        status = result.get("status") or "?"
        detail = str(result.get("reason") or "")[:200]
        lines.append(
            f"🪶 [body] {name} 槽位 · slot {result.get('slot_at')} → {status}"
            + (f" — {detail}" if detail else "")
        )
    return lines


# ═══════════════════════════════════════════════════════════
# 一轮 / 一个循环 · One cycle & the process loop
# ═══════════════════════════════════════════════════════════


async def _maybe_run_evidence_step(profile: str) -> Optional[dict]:
    """复盘槽位跑完后**同路径**跑证据化学习决策（#134 · M5 · opt-in 旁路）.

    ``shepherd-body review`` 接管复盘后，``run_learning_loop`` 整轮不跑（职责移交，
    见 docs/design/learning-loop.md §6.3）—— 证据化决策这一步骤随复盘执行体一起跑
    （learning-review-evidence.md §9.5）：开关关 ⇒ ``run_evidence_step`` 返回
    ``{"enabled": False}``，一步不跑；失败只记日志，绝不影响槽位留痕。
    """
    try:
        from ..learning.evidence_wiring import run_evidence_step

        outcome = run_evidence_step(profile)
        if not outcome.get("enabled"):
            return None
        return outcome
    except Exception as exc:  # noqa: BLE001 - 旁路：失败不影响复盘执行体
        logger.warning(
            "执行体 review 的证据化决策步骤失败（槽位不受影响）· evidence step failed: %s",
            exc,
        )
        return {"error": f"{type(exc).__name__}: {exc}"}


async def run_slot(
    cfg: BodyConfig,
    slot_at: datetime,
    *,
    driver: Optional[BodyDriver] = None,
) -> dict:
    """跑一个槽位 → 落库 · Run one slot and record it. 失败也落库（不静默）。"""
    run_driver = driver or get_driver(cfg.name)
    outcome: dict[str, Any]
    status = "error"
    try:
        persona = load_persona(cfg)
        identity = load_identity(cfg)
        ctx = BodyContext(
            config=cfg, persona=persona, identity=identity, slot_at=slot_at
        )
        from ..cron.executor import owner_env_scope

        with owner_env_scope(identity.environment):
            outcome = await run_driver(ctx)
        if not isinstance(outcome, dict):
            outcome = {"status": "error", "reason": f"非法返回类型: {type(outcome).__name__}"}
        status = str(outcome.get("status") or "ok")
        if status == "ok" and cfg.name == BODY_REVIEW:
            evidence = await _maybe_run_evidence_step(cfg.profile)
            if evidence:
                outcome["evidence_decisions"] = evidence
    except BodyError as exc:
        outcome = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}
    except Exception as exc:  # noqa: BLE001 - 驱动器崩溃 ⇒ 明确失败，不静默
        logger.exception("执行体 %s 驱动器异常 · driver raised", cfg.name)
        outcome = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}

    record_slot(cfg.name, cfg.profile, slot_at, status=status, detail=outcome)
    outcome.setdefault("body", cfg.name)
    outcome["slot_at"] = _fmt_ts(slot_at)
    return outcome


async def run_body_cycle(
    name: str,
    *,
    config: Optional[dict] = None,
    profile: Optional[str] = None,
    driver: Optional[BodyDriver] = None,
    now: Optional[datetime] = None,
    emit: bool = True,
) -> dict:
    """跑**一个**排班周期（可能含多个补跑槽位）· Run one scheduling cycle."""
    cfg = resolve_body(name, config=config, profile=profile)
    if not cfg.enabled:
        reason = (
            f"执行体未启用 · body disabled: deployment.{CONFIG_SECTION}.{name}.enabled"
        )
        if emit:
            _emit([f"⏸️ [body] {name} 未启用 · disabled — {reason}"])
        return {"status": "disabled", "body": name, "reason": reason, "ran": 0}

    now = now or datetime.now()
    last_slot = load_last_slot(name, cfg.profile)
    plan = plan_body_run(
        now=now,
        interval_seconds=cfg.interval_seconds,
        catch_up_max=cfg.catch_up_max,
        last_slot=last_slot,
    )
    if emit:
        _emit(
            startup_lines(cfg, plan=plan)
            if last_slot is None
            else [
                f"🪶 [body] {name} 排班 · schedule — reason={plan.reason} "
                f"due={plan.due} slots={len(plan.slots)} missed={plan.missed} "
                f"dropped={plan.dropped} next_due_at={_fmt_ts(plan.next_due_at)}"
            ]
        )

    results: list[dict] = []
    for slot_at in plan.slots:
        results.append(await run_slot(cfg, slot_at, driver=driver))

    return {
        "status": "ok",
        "body": name,
        "profile": cfg.profile,
        "reason": plan.reason,
        "due": plan.due,
        "ran": len(results),
        "missed": plan.missed,
        "dropped": plan.dropped,
        "next_due_at": _fmt_ts(plan.next_due_at),
        # 精确值：字符串版只给日志/JSON 看，**进程循环必须用这个** ——
        # 秒精度字符串往返会把「到点时刻」截断到整秒，循环据此提前醒来 ⇒
        # 那一轮 elapsed < 周期 ⇒ 判为 idle ⇒ 白白空转一轮。
        "next_due_at_dt": plan.next_due_at,
        "results": results,
    }


async def run_body_loop(
    name: str,
    *,
    config: Optional[dict] = None,
    profile: Optional[str] = None,
    driver: Optional[BodyDriver] = None,
    once: bool = False,
    max_cycles: Optional[int] = None,
    stop_event: Optional[Any] = None,
    block_seconds: float = DEFAULT_BLOCK_SECONDS,
    now_fn: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict:
    """**独立进程**的主循环 · The standalone-process loop.

    与网关内线程的关键差别：这个循环活在**自己的进程**里。网关重启不碰它；
    它重启也不碰网关（排班时钟在库里，两边都接着算）。

    ``once`` / ``max_cycles`` 用于验证与一次性触发（OS 定时器可以只用 ``once``）；
    ``stop_event`` 用于优雅退出（``set()`` 后本循环在下一个睡眠分片退出）。
    """
    cfg = resolve_body(name, config=config, profile=profile)
    if not cfg.enabled:
        reason = (
            f"执行体未启用 · body disabled: deployment.{CONFIG_SECTION}.{name}.enabled"
        )
        _emit([f"⏸️ [body] {name} 未启用 · disabled — {reason}"])
        return {"status": "disabled", "body": name, "reason": reason, "cycles": 0}

    started = now_fn()
    _emit(
        [
            f"🪶 [body] {name} 独立进程启动 · standalone process started "
            f"pid={os.getpid()} ppid={os.getppid()} "
            f"mode={'once' if once else 'loop'}",
            *startup_lines(cfg),
        ]
    )

    cycles = 0
    runs: list[dict] = []
    while True:
        # ⚠️ 排班判据与睡眠都用**同一个**时钟（``now_fn``）：两处各读一次真实时间
        # 会让「刚跑完的那一轮」与「睡到几点」差出一次调用的耗时 —— 注入时钟
        # （验证 / 回放）时更会直接错位，判据落在真实墙钟上。
        outcome = await run_body_cycle(
            name, config=config, profile=profile, driver=driver,
            now=now_fn(), emit=False,
        )
        cycles += 1
        runs.append(outcome)
        # 每个周期都留痕（人类可读）：长活进程的 `run` 否则只有槽位表、
        # journal 里一个字都没有 —— 「跑了什么 / 欠了几轮 / 放弃了几轮」不可见。
        _emit(cycle_lines(name, outcome))
        if outcome.get("status") != "ok":
            break
        if once or (max_cycles is not None and cycles >= int(max_cycles)):
            break

        # 睡到下一槽位，但**分段睡**：停用信号 / 配置变更 / 优雅退出都能及时生效。
        # ⚠️ 用 `next_due_at_dt`（精确 datetime）而不是 `next_due_at`（秒精度字符串）：
        # 字符串往返会把到点时刻截断到整秒 ⇒ 循环提前醒来 ⇒ 那一轮判为 idle ⇒
        # 白空转一轮（实测：3.6s 周期下第二轮直接空转）。
        next_due = outcome.get("next_due_at_dt") or _parse_ts(
            outcome.get("next_due_at")
        ) or (now_fn() + timedelta(seconds=cfg.interval_seconds))
        while True:
            if stop_event is not None and getattr(stop_event, "is_set", lambda: False)():
                _emit([f"🛑 [body] {name} 收到停止信号 · stop requested"])
                return {
                    "status": "stopped",
                    "body": name,
                    "cycles": cycles,
                    "runs": runs,
                }
            remaining = (next_due - now_fn()).total_seconds()
            if remaining <= 0:
                break
            await sleep(min(remaining, max(float(block_seconds), 0.1)))

    same_day = (now_fn() - started).total_seconds()
    _emit(
        [
            f"🪶 [body] {name} 退出 · exiting — cycles={cycles} "
            f"elapsed={same_day:.0f}s "
            f"status={runs[-1].get('status') if runs else 'none'}"
        ]
    )
    return {
        "status": "ok" if runs and runs[-1].get("status") == "ok" else "error",
        "body": name,
        "cycles": cycles,
        "runs": runs,
    }


# ═══════════════════════════════════════════════════════════
# 人用入口 · CLI（独立进程的启动点）
# ═══════════════════════════════════════════════════════════


def _resolve_config(args: argparse.Namespace) -> dict:
    """读配置的 profile：``--config-profile`` → ``--profile`` → 环境。"""
    profile = args.config_profile or args.profile or os.environ.get("SHEPHERD_PROFILE", "")
    if not profile:
        return {}
    from ..config_loader import load_profile_config

    return load_profile_config(profile)


def _cmd_list(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    rows = []
    for name in BODY_NAMES:
        cfg = resolve_body(name, config=config, profile=args.profile)
        rows.append(cfg.as_dict())
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    print("执行体 · execution bodies")
    for row in rows:
        state = "enabled" if row["enabled"] else "disabled"
        print(
            f"  - {row['name']:<8} [{state}] soul=souls/{row['soul']}.md "
            f"lang={row['language']} interval={row['interval_hours']:g}h "
            f"catch_up_max={row['catch_up_max']} profile={row['profile'] or '(未声明)'}"
        )
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    cfg = resolve_body(args.name, config=config, profile=args.profile)
    payload: dict[str, Any] = {"config": cfg.as_dict()}
    try:
        persona = load_persona(cfg)
        payload["persona"] = {
            "soul": persona.soul,
            "language": persona.language,
            "sha": persona.digest,
            "chars": persona.chars,
            "path": persona.path,
        }
        if args.print_soul:
            payload["persona"]["text"] = persona.text
    except BodyError as exc:
        payload["persona"] = {"error": str(exc)}
    try:
        identity = load_identity(cfg)
        payload["identity"] = {
            "profile": identity.profile,
            "model": identity.model,
            "provider": identity.provider,
            "skill_dirs": len(identity.skill_dirs),
            "credential_keys": identity.credential_keys,
        }
    except BodyError as exc:
        payload["identity"] = {"error": str(exc)}
    last_slot = load_last_slot(cfg.name, cfg.profile)
    payload["last_slot"] = _fmt_ts(last_slot) if last_slot else None
    payload["recent_slots"] = load_slots(cfg.name, cfg.profile, limit=args.limit)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    cfg = resolve_body(args.name, config=config, profile=args.profile)
    now = _parse_ts(args.now) if args.now else None
    plan = plan_body_run(
        now=now or datetime.now(),
        interval_seconds=cfg.interval_seconds,
        catch_up_max=cfg.catch_up_max,
        last_slot=load_last_slot(cfg.name, cfg.profile),
    )
    print(
        json.dumps(
            {
                "body": cfg.name,
                "reason": plan.reason,
                "due": plan.due,
                "slots": [_fmt_ts(s) for s in plan.slots],
                "missed": plan.missed,
                "dropped": plan.dropped,
                "next_due_at": _fmt_ts(plan.next_due_at),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    outcome = asyncio.run(
        run_body_loop(
            args.name,
            config=config,
            profile=args.profile,
            once=args.once,
            max_cycles=args.max_cycles,
        )
    )
    print(json.dumps(outcome, ensure_ascii=False, indent=2, default=str))
    if outcome.get("status") == "disabled":
        return 3
    return 0 if outcome.get("status") == "ok" else 1


def build_parser() -> argparse.ArgumentParser:
    """执行体 CLI · Execution-body CLI（人用；智能体侧不需要它）。"""
    parser = argparse.ArgumentParser(
        prog="shepherd-body",
        description="框架 SOUL 执行体 —— 独立进程 · 只读人格 · 漏跑补执行",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    def _common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--profile", default=None,
            help="归属 profile（身份来源 · owner profile for identity）",
        )
        p.add_argument(
            "--config-profile", default=None,
            help="读配置的 profile（缺省同 --profile，再缺省 $SHEPHERD_PROFILE）",
        )

    p_list = sub.add_parser("list", help="列出执行体及其开关状态")
    _common(p_list)
    p_list.add_argument("--json", action="store_true", help="JSON 输出")
    p_list.set_defaults(func=_cmd_list)

    p_show = sub.add_parser("show", help="看一个执行体的接线（人格 / 身份 / 最近槽位）")
    _common(p_show)
    p_show.add_argument("name", choices=BODY_NAMES, help="执行体名")
    p_show.add_argument("--print-soul", action="store_true",
                        help="同时打印人格全文（只读查看入口）")
    p_show.add_argument("--limit", type=int, default=5, help="最近槽位数")
    p_show.set_defaults(func=_cmd_show)

    p_plan = sub.add_parser("plan", help="只看排班判据（不执行、不起进程）")
    _common(p_plan)
    p_plan.add_argument("name", choices=BODY_NAMES, help="执行体名")
    p_plan.add_argument("--now", default=None, help="把 now 钉在某个时刻（排错用）")
    p_plan.set_defaults(func=_cmd_plan)

    p_run = sub.add_parser("run", help="跑执行体（默认长活；--once 跑一个周期）")
    _common(p_run)
    p_run.add_argument("name", choices=BODY_NAMES, help="执行体名")
    p_run.add_argument("--once", action="store_true", help="只跑一个排班周期后退出")
    p_run.add_argument("--max-cycles", type=int, default=None,
                       help="跑满 N 个周期后退出（验证用）")
    p_run.set_defaults(func=_cmd_run)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """``shepherd-body`` 入口 · Console-script entry."""
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (BodyError, FileNotFoundError) as exc:
        # 配置读不到 / 身份不存在 / 人格缺失 —— 一律**明确报错**（不是 traceback，
        # 也绝不静默降级成「跑过了」）。退出码 2 = 环境问题，3 = 执行体没开。
        print(f"⛔ [body] {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":  # pragma: no cover - 直接执行时的入口
    raise SystemExit(main())
