"""项目知识库灰度 · KB rollout — four flags, gated entry points, metrics.

为什么需要这一层
    项目归属 + 知识库这一批能力（群 → 项目绑定 / 知识库脚手架 / 检索 /
    收件箱 + 整理者）是**同一个上线批次**。它们单独看都验证过了，但一起打开
    就是一次不可逆的行为变化：会话键多了项目维度、群历史会被回填、正式知识区
    会被整理者改写。上线保险要能回答三个问题 ——

    1. **怎么只开一个群 / 一只羊**（灰度）；
    2. **开着的时候怎么看见它在干活、干得怎么样**（指标）；
    3. **出事时怎么在 5 分钟内退回**（开关关掉 = 回到接线前）。

本模块就是这三个问题的唯一落点（设计：``docs/design/kb-rollout-canary.md``）。

四个开关（默认全部 ``false``，值只写 ``config_loader.DEFAULT_CONFIG``）::

    projects.enabled           项目绑定与会话键（群话题 → 项目域）
    knowledge.enabled          知识库脚手架与检索（受门禁的生产入口）
    curator.enabled            收件箱整理（受门禁的生产入口）
    gateway.topic_sync.enabled 话题历史同步（既有开关，C6 已接线）

    ⚠️ 简称 ``topic_sync.enabled`` **不是**独立键：唯一真源是既有键
    ``gateway.topic_sync.enabled``（见 ``docs/design/topic-sync.md``）——
    再起一个别名键等于造第二份默认值。

关闭语义 · Off means "before wiring"
    - ``projects.enabled`` 关 ⇒ 群话题会话键**不含**项目域（回落 per-user，
      与 C3 接线前逐字一致）；``/new`` 也不按项目域封存共享会话。
    - ``knowledge.enabled`` 关 ⇒ :func:`search_knowledge` /
      :func:`scaffold_knowledge` 直接返回 ``enabled=False``，**不调用**检索器 /
      **不建目录**（零副作用）；生产读入口 ``knowledge`` 工具
      （``knowledge/tool.py``）在入口处读 :func:`knowledge_enabled`，关 ⇒ 返回结构化
      ``knowledge_disabled`` 回执，**不读文件 / 不探测目录**。
    - ``curator.enabled`` 关 ⇒ :func:`curate_knowledge` 直接返回
      ``enabled=False``，收件箱**只进不出**（积压可见，但不改写正式区）。
    - ``gateway.topic_sync.enabled`` 关 ⇒ 不拉历史、不写库、不加标注（C6 语义）。

    关闭时**留痕**（``logging`` warning，每进程每键一次）—— 关不等于静默。

受门禁的生产入口 · Gated entry points
    ``knowledge.*`` / ``curator`` 三个模块是**库**（只做一件事，不读开关），门禁都在
    调用方这一层。生产入口有四处：

    * :func:`search_knowledge` / :func:`curate_knowledge` /
      :func:`scaffold_knowledge` —— 本模块（唯一会记指标的地方）；
    * ``knowledge`` 工具（``knowledge/tool.py``）—— 入口第一件事读
      :func:`knowledge_enabled`（同一个键、同一个 ``agent`` 口径 = 当前 profile），
      关 ⇒ 返回结构化 ``knowledge_disabled`` 回执，**不读文件 / 不探测目录**；
      开 ⇒ 才去调 ``knowledge.search`` 的读函数（开时行为与接线前逐字一致）。

    除这四处，直接 import ``knowledge.search`` / ``knowledge.curator`` 视为绕过灰度
    （只允许脚手架与测试这么做）。

    ⚠️ ``curator.enabled`` 的调用方现状（0.4.1 · 诚实口径）：
    收件箱整理在框架里**没有**自动调度（网关消息、后台循环、cron 都没接）；
    唯一的生产调用方是 CLI 按需入口 ``python -m shepherd.rollout curate``
    （运维可以拿 cron 按需调它）。且 ``curator.agent`` 默认 ``null``、项目又没指派
    ``curator`` 角色 ⇒ ``curator.run`` 直接 ``skipped_reason=no_curator``（零写入）：
    **单独把 ``curator.enabled`` 打开是 no-op** —— 必须同时给出整理者。

指标 · Metrics
    ``同步耗时`` / ``飞书 API 失败率`` / ``truncated 次数`` 来自
    :func:`record_sync`（在 ``gateway/group_context.sync_for_lane`` 接线：
    每轮话题同步记一条），``检索 p95`` 来自 :func:`record_search`，
    ``inbox 积压`` 直接读知识库 ``inbox/``（durable，不靠内存计数）。

    事件落在 ``$SHEPHERD_HOME/metrics/rollout-YYYYMMDD.jsonl``（追加写、
    单行一条、目录可用 ``SHEPHERD_ROLLOUT_METRICS_DIR`` 覆盖）。**不建表**：
    灰度指标是**上线期**的读数，不该为了它改生产库结构。写失败只 ``debug``
    —— 指标是旁路，绝不能拖垮消息处理。

CLI（运维读数与受门禁动作）::

    python -m shepherd.rollout status
    python -m shepherd.rollout metrics --days 1 --project prj-x --json
    python -m shepherd.rollout search --project prj-x --query 端口
    python -m shepherd.rollout curate --project prj-x [--dry-run]
    python -m shepherd.rollout scaffold --project prj-x --confirm

Design: docs/design/kb-rollout-canary.md
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .paths import get_shepherd_home

logger = logging.getLogger(__name__)

# ── 开关 · Flags ──────────────────────────────────────────────────────
# 🔴 默认值不在这里（单一真源 = ``config_loader.DEFAULT_CONFIG``）；
#    本模块只声明**点分路径**，值一律经 ``load_feature_flag`` 现读。
PROJECTS_ENABLED = "projects.enabled"
KNOWLEDGE_ENABLED = "knowledge.enabled"
CURATOR_ENABLED = "curator.enabled"
#: 简称 ``topic_sync.enabled``；真源是既有键（话题同步接线时已声明）。
TOPIC_SYNC_ENABLED = "gateway.topic_sync.enabled"

#: 本批次四个开关（顺序 = 灰度顺序，``topic_sync`` 排在最后等权限）。
FLAGS: tuple[str, ...] = (
    PROJECTS_ENABLED,
    KNOWLEDGE_ENABLED,
    CURATOR_ENABLED,
    TOPIC_SYNC_ENABLED,
)

#: 指标目录覆盖（测试 / 多实例隔离用；缺省 ``$SHEPHERD_HOME/metrics``）。
METRICS_DIR_ENV = "SHEPHERD_ROLLOUT_METRICS_DIR"
METRICS_FILE_PREFIX = "rollout-"

#: 只报警一次（每进程每键），避免开关读坏时每轮刷屏。
_WARNED: set[str] = set()

#: 事件种类。
KIND_TOPIC_SYNC = "topic_sync"
KIND_SEARCH = "search"
KIND_CURATOR = "curator"

#: 权限未获批的失败分类（飞书 230027）；``topic_sync.disabled_by_permission``
#: 指标用它把「没开」与「同步失败」分开，避免把前者误读成后者。
ERROR_PERMISSION = "permission"


def flag(path: str, *, agent: str = "", base_dir: str | None = None) -> bool:
    """读一个开关（**唯一入口**，失败 ⇒ 关 + 留痕）.

    Args:
        path: 点分键名（必须是 :data:`FLAGS` 之一，或至少已在
            ``DEFAULT_CONFIG`` 声明 —— 未声明时 ``load_feature_flag`` 会报错，
            这里按「关」处理并留痕：灰度期宁可不生效，也不要半个功能上线）。
        agent: 空 = 实例层；非空 = 实例层 + 该 Profile 覆盖（灰度维度）。
        base_dir: 配置根覆盖（测试 / 多实例）。

    Returns:
        生效的布尔值；读不到 ⇒ ``False``（fail-closed）。
    """
    dotted = str(path or "").strip()
    try:
        from .config_loader import load_feature_flag

        # ⚠️ 传**参数本身**（不是先归一化的局部变量）：配置消费者扫描器靠
        #    「入口包装函数 + 调用点常量」判定活键，参数名一变就漏判成死键。
        return bool(load_feature_flag(path, agent=agent or "", base_dir=base_dir))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮调用方
        if dotted not in _WARNED:
            _WARNED.add(dotted)
            logger.warning(
                "rollout: 开关 %s 读取失败（agent=%s）⇒ 按「关」处理: %s",
                dotted,
                agent or "-",
                exc,
            )
        else:
            logger.debug("rollout: 开关 %s 仍读取失败: %s", dotted, exc)
        return False


def projects_enabled(*, agent: str = "", base_dir: str | None = None) -> bool:
    """项目绑定与会话键是否启用 · Is the project domain enabled?"""
    return flag(PROJECTS_ENABLED, agent=agent, base_dir=base_dir)


def knowledge_enabled(*, agent: str = "", base_dir: str | None = None) -> bool:
    """知识库脚手架与检索是否启用 · Is project-KB access enabled?

    消费方：``rollout.search_knowledge`` / ``rollout.scaffold_knowledge``，以及生产读入口
    ``knowledge`` 工具（``knowledge/tool.py`` 在入口第一件事读它；关 ⇒ 结构化拒绝，
    不读文件、不探测目录）。
    """
    return flag(KNOWLEDGE_ENABLED, agent=agent, base_dir=base_dir)


def curator_enabled(*, agent: str = "", base_dir: str | None = None) -> bool:
    """收件箱整理是否启用 · Is inbox curation enabled?

    ⚠️ 只门禁按需入口 :func:`curate_knowledge`（CLI ``python -m shepherd.rollout curate``）——
    框架里没有自动调度（0.4.1）。且单独打开它不会让任何事发生：``curator.agent`` 默认
    ``null``、项目又没指派 ``curator`` 角色 ⇒ 跑一轮也是 ``skipped_reason=no_curator``。
    """
    return flag(CURATOR_ENABLED, agent=agent, base_dir=base_dir)


def topic_sync_enabled(*, agent: str = "", base_dir: str | None = None) -> bool:
    """话题历史同步是否启用（与 ``gateway.topic_sync.enabled()`` 同一真源）."""
    return flag(TOPIC_SYNC_ENABLED, agent=agent, base_dir=base_dir)


def project_domain(
    project_id: str, *, agent: str = "", base_dir: str | None = None
) -> str:
    """**会话键里的项目域**（开关关 ⇒ ``''``，回落 per-user）· Effective project domain.

    这是 ``gateway/core.py`` 建会话时唯一该用的口径：开关判定与「空 id」判定在
    一处 —— 两处各写一个 ``if`` 迟早分叉（一处漏判 = 有人被灰度了、有人没有）。
    """
    pid = str(project_id or "").strip()
    if not pid:
        return ""
    return pid if projects_enabled(agent=agent, base_dir=base_dir) else ""


def flags_status(*, agent: str = "", base_dir: str | None = None) -> dict[str, bool]:
    """四个开关的当前生效值（实例层 + 可选 Profile 覆盖）· Effective flags."""
    return {
        dotted: flag(dotted, agent=agent, base_dir=base_dir) for dotted in FLAGS
    }


# ── 受门禁的生产入口 · Gated entry points ─────────────────────────────


def search_knowledge(
    query: str,
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    limit: int = 20,
    path_glob: str | Sequence[str] | None = None,
    agent: str = "",
    base_dir: str | None = None,
    metrics_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """知识库检索的**受门禁入口**（关 ⇒ 不调用检索器）· Gated search.

    Returns:
        ``{"enabled": bool, "reason": str, "count": int, "hits": [...]}``。
        关时 ``hits`` 恒为空（**不**偷偷检索一遍再丢掉结果）。
    """
    if not knowledge_enabled(agent=agent, base_dir=base_dir):
        return {"enabled": False, "reason": "knowledge_disabled", "count": 0, "hits": []}

    from .knowledge.search import search_project  # 惰性：关着就不加载

    started = time.monotonic()
    ok = False
    hits: list[dict[str, Any]] = []
    reason = ""
    try:
        hits = search_project(
            query,
            path_glob=path_glob,
            max_results=limit,
            root=root,
            project_id=project_id,
        )
        ok = True
        return {"enabled": True, "reason": "", "count": len(hits), "hits": hits}
    except Exception as exc:  # noqa: BLE001 - 检索失败回到「没有命中」，如实报原因
        reason = f"{type(exc).__name__}: {exc}"
        return {"enabled": True, "reason": reason, "count": 0, "hits": []}
    finally:
        record_search(
            ok=ok,
            hits=len(hits),
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            agent=agent,
            metrics_dir=metrics_dir,
        )


def curate_knowledge(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    trigger: str = "batch",
    dry_run: bool = False,
    agent: str = "",
    base_dir: str | None = None,
    metrics_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """整理一轮的**受门禁入口**（关 ⇒ 零写入）· Gated curation.

    Returns:
        ``{"enabled": bool, "reason": str, ...报告字段}``。关时除
        ``enabled`` / ``reason`` 外不承诺任何字段 —— 一轮都没跑。
    """
    if not curator_enabled(agent=agent, base_dir=base_dir):
        return {"enabled": False, "reason": "curator_disabled"}

    from .knowledge import curator  # 惰性：关着就不加载

    started = time.monotonic()
    ok = False
    data: dict[str, Any] = {}
    try:
        report = curator.run(
            root=root,
            project_id=project_id,
            trigger=trigger,
            dry_run=dry_run,
            base_dir=base_dir,
        )
        data = report.as_dict()
        ok = not data.get("failed")
        return {"enabled": True, "reason": "", **data}
    finally:
        record_curator(
            ok=ok,
            merged=int(data.get("merged") or 0),
            rejected=int(data.get("rejected") or 0),
            failed=int(data.get("failed") or 0),
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            agent=agent,
            metrics_dir=metrics_dir,
        )


def scaffold_knowledge(
    project_id: str,
    *,
    confirmed: bool = False,
    home: str | os.PathLike[str] | None = None,
    git_remote: str | None = None,
    vault_name: str | None = None,
    agent: str = "",
    base_dir: str | None = None,
) -> dict[str, Any]:
    """建知识库的**受门禁入口**（关 ⇒ 一个目录都不建）· Gated scaffold.

    ``confirmed=False`` 由下层抛 ``KbConfirmationRequired``（零副作用），
    本函数不替调用方确认 —— 副作用操作的确认位必须来自人。
    """
    if not knowledge_enabled(agent=agent, base_dir=base_dir):
        return {"enabled": False, "reason": "knowledge_disabled"}

    from .knowledge.scaffold import scaffold_project_kb  # 惰性

    result = scaffold_project_kb(
        project_id,
        confirmed=confirmed,
        home=home,
        git_remote=git_remote,
        vault_name=vault_name,
    )
    return {"enabled": True, "reason": "", **asdict(result)}


# ── 指标：写 · Metrics sink ───────────────────────────────────────────


def resolve_metrics_dir(path: str | os.PathLike[str] | None = None) -> Path:
    """指标目录（参数 > ``SHEPHERD_ROLLOUT_METRICS_DIR`` > ``$SHEPHERD_HOME/metrics``）."""
    if path is not None:
        return Path(os.path.expanduser(str(path)))
    override = os.environ.get(METRICS_DIR_ENV, "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return Path(get_shepherd_home()) / "metrics"


def _metrics_file(day: datetime, directory: Path) -> Path:
    return directory / f"{METRICS_FILE_PREFIX}{day.strftime('%Y%m%d')}.jsonl"


def record(kind: str, *, metrics_dir: str | os.PathLike[str] | None = None, **fields: Any) -> None:
    """追加一条指标事件（失败只 debug —— 指标是旁路，不是主路径）.

    单行 JSON + ``O_APPEND``：并发进程各写各的行，不建锁（每条 < PIPE_BUF）。
    """
    event = {"ts": round(time.time(), 3), "kind": str(kind or ""), **fields}
    try:
        directory = resolve_metrics_dir(metrics_dir)
        directory.mkdir(parents=True, exist_ok=True)
        target = _metrics_file(datetime.now().astimezone(), directory)
        line = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode()
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as exc:  # noqa: BLE001 - 任何写失败都不得影响调用方
        logger.debug("rollout: 指标写入失败（kind=%s）: %s", kind, exc)


def record_sync(
    *,
    ok: bool,
    error_kind: str = "",
    truncated: bool = False,
    elapsed_ms: float = 0.0,
    agent: str = "",
    metrics_dir: str | os.PathLike[str] | None = None,
) -> None:
    """记一次话题同步（耗时 / 成败 / 失败分类 / 是否截断）."""
    record(
        KIND_TOPIC_SYNC,
        metrics_dir=metrics_dir,
        ok=bool(ok),
        error=str(error_kind or ""),
        truncated=bool(truncated),
        elapsed_ms=round(float(elapsed_ms), 1),
        agent=agent or "",
    )


def record_search(
    *,
    ok: bool,
    hits: int,
    elapsed_ms: float,
    agent: str = "",
    metrics_dir: str | os.PathLike[str] | None = None,
) -> None:
    """记一次知识库检索（p95 的来源）."""
    record(
        KIND_SEARCH,
        metrics_dir=metrics_dir,
        ok=bool(ok),
        hits=int(hits),
        elapsed_ms=round(float(elapsed_ms), 1),
        agent=agent or "",
    )


def record_curator(
    *,
    ok: bool,
    merged: int,
    rejected: int,
    failed: int,
    elapsed_ms: float,
    agent: str = "",
    metrics_dir: str | os.PathLike[str] | None = None,
) -> None:
    """记一轮整理（合并 / 退回 / 失败 / 耗时）."""
    record(
        KIND_CURATOR,
        metrics_dir=metrics_dir,
        ok=bool(ok),
        merged=int(merged),
        rejected=int(rejected),
        failed=int(failed),
        elapsed_ms=round(float(elapsed_ms), 1),
        agent=agent or "",
    )


# ── 指标：读 · Metrics aggregation ────────────────────────────────────


def load_events(
    *,
    days: int = 1,
    now: datetime | None = None,
    metrics_dir: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """读最近 ``days`` 天的事件（跨天文件；坏行跳过，不炸）."""
    count = max(1, int(days))
    stamp = now or datetime.now().astimezone()
    directory = resolve_metrics_dir(metrics_dir)
    events: list[dict[str, Any]] = []
    for offset in range(count):
        target = _metrics_file(stamp - timedelta(days=offset), directory)
        try:
            text = target.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
    events.sort(key=lambda item: float(item.get("ts") or 0.0))
    return events


def _percentile(values: Sequence[float], pct: float) -> float:
    """nearest-rank 百分位（样本少时也稳定；空样本 ⇒ 0.0）."""
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = max(1, min(len(ordered), round(pct / 100.0 * len(ordered))))
    return ordered[rank - 1]


def _elapsed_stats(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "p50": round(_percentile(values, 50), 1),
        "p95": round(_percentile(values, 95), 1),
        "max": round(max(float(value) for value in values), 1),
    }


def _pending_inbox(project_id: str) -> int | None:
    """一个项目的 inbox 积压（读不到 ⇒ ``None``，不猜 0）."""
    try:
        from .flow import project_store
        from .knowledge.inbox import pending_count

        kb = project_store.get_kb(project_id)
        if kb is None or not kb.repo_path:
            return None
        return int(pending_count(root=kb.repo_path))
    except Exception as exc:  # noqa: BLE001
        logger.debug("rollout: inbox 积压读取失败（%s）: %s", project_id, exc)
        return None


def _topics_truncated(*, db_path: str | None = None) -> int | None:
    """``topic_sync_state`` 里「上次同步被截断」的话题数（durable 读数）."""
    import sqlite3

    from .paths import get_runtime_db_path

    path = db_path or get_runtime_db_path()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM topic_sync_state WHERE truncated = 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        # 表还没建 / 库不可读 ⇒ 无可报告（不是 0）
        return None
    return int(row[0]) if row else 0


def snapshot(
    *,
    days: int = 1,
    project_ids: Iterable[str] = (),
    agent: str = "",
    base_dir: str | None = None,
    metrics_dir: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
    runtime_db: str | None = None,
) -> dict[str, Any]:
    """灰度读数快照（开关 + 同步 / 检索 / 整理 / 积压）· Rollout snapshot."""
    events = load_events(days=days, now=now, metrics_dir=metrics_dir)
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_kind.setdefault(str(event.get("kind") or ""), []).append(event)

    syncs = by_kind.get(KIND_TOPIC_SYNC, [])
    sync_elapsed = [float(item.get("elapsed_ms") or 0.0) for item in syncs]
    failures = [item for item in syncs if not item.get("ok")]
    failure_kinds: dict[str, int] = {}
    for item in failures:
        kind = str(item.get("error") or "unknown")
        failure_kinds[kind] = failure_kinds.get(kind, 0) + 1

    searches = by_kind.get(KIND_SEARCH, [])
    search_elapsed = [float(item.get("elapsed_ms") or 0.0) for item in searches]
    empty_searches = [item for item in searches if int(item.get("hits") or 0) == 0]

    curations = by_kind.get(KIND_CURATOR, [])
    curate_elapsed = [float(item.get("elapsed_ms") or 0.0) for item in curations]

    flags = flags_status(agent=agent, base_dir=base_dir)
    inbox: dict[str, int | None] = {}
    for pid in project_ids:
        key = str(pid or "").strip()
        if key:
            inbox[key] = _pending_inbox(key)
    known_backlog = [value for value in inbox.values() if value is not None]

    return {
        "generated_at": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
        "window_days": max(1, int(days)),
        "flags": flags,
        "topic_sync": {
            "enabled": flags[TOPIC_SYNC_ENABLED],
            # 「没开」≠「同步失败」：权限未获批时恒为 1（C0 的硬约束）。
            "disabled_by_permission": 0 if flags[TOPIC_SYNC_ENABLED] else 1,
            "runs": len(syncs),
            "failures": len(failures),
            "failure_rate": round(len(failures) / len(syncs), 4) if syncs else 0.0,
            "failures_by_kind": failure_kinds,
            "truncated_runs": sum(1 for item in syncs if item.get("truncated")),
            "elapsed_ms": _elapsed_stats(sync_elapsed),
            "topics_truncated": _topics_truncated(db_path=runtime_db),
        },
        "search": {
            "queries": len(searches),
            "p95_ms": _elapsed_stats(search_elapsed)["p95"],
            "max_ms": _elapsed_stats(search_elapsed)["max"],
            "empty_rate": round(len(empty_searches) / len(searches), 4) if searches else 0.0,
        },
        "curator": {
            "runs": len(curations),
            "merged": sum(int(item.get("merged") or 0) for item in curations),
            "rejected": sum(int(item.get("rejected") or 0) for item in curations),
            "failed": sum(int(item.get("failed") or 0) for item in curations),
            "elapsed_ms": _elapsed_stats(curate_elapsed),
        },
        "inbox": {
            "projects": inbox,
            "total": sum(known_backlog) if known_backlog else 0,
        },
    }


def render_text(data: Mapping[str, Any]) -> str:
    """把快照渲染成**纯文本行**（不画表格：表格在聊天窗里会退化成一坨管道符）."""
    lines: list[str] = ["灰度快照 · rollout snapshot"]
    lines.append(f"  生成时间 {data.get('generated_at', '-')} · 窗口 {data.get('window_days', 1)} 天")

    lines.append("开关 · flags")
    for dotted, value in (data.get("flags") or {}).items():
        lines.append(f"  {dotted:32s} {'on' if value else 'off'}")

    sync = data.get("topic_sync") or {}
    elapsed = sync.get("elapsed_ms") or {}
    lines.append("话题同步 · topic_sync")
    lines.append(
        f"  runs {sync.get('runs', 0)} · failures {sync.get('failures', 0)}"
        f" · failure_rate {float(sync.get('failure_rate') or 0.0):.2%}"
    )
    lines.append(
        f"  elapsed_ms p50/p95/max {elapsed.get('p50', 0.0)}/{elapsed.get('p95', 0.0)}"
        f"/{elapsed.get('max', 0.0)}"
    )
    lines.append(
        f"  truncated_runs {sync.get('truncated_runs', 0)}"
        f" · topics_truncated {sync.get('topics_truncated')}"
    )
    kinds = sync.get("failures_by_kind") or {}
    lines.append(
        "  failures_by_kind "
        + (", ".join(f"{key}={value}" for key, value in sorted(kinds.items())) or "-")
    )
    lines.append(
        f"  topic_sync.disabled_by_permission {sync.get('disabled_by_permission', 0)}"
    )

    search = data.get("search") or {}
    lines.append("检索 · search")
    lines.append(
        f"  queries {search.get('queries', 0)} · p95_ms {search.get('p95_ms', 0.0)}"
        f" · max_ms {search.get('max_ms', 0.0)}"
        f" · empty_rate {float(search.get('empty_rate') or 0.0):.2%}"
    )

    curator = data.get("curator") or {}
    cur_elapsed = curator.get("elapsed_ms") or {}
    lines.append("整理 · curator")
    lines.append(
        f"  runs {curator.get('runs', 0)} · merged {curator.get('merged', 0)}"
        f" · rejected {curator.get('rejected', 0)} · failed {curator.get('failed', 0)}"
        f" · p95_ms {cur_elapsed.get('p95', 0.0)}"
    )

    inbox = data.get("inbox") or {}
    lines.append("收件箱积压 · inbox backlog")
    projects = inbox.get("projects") or {}
    if projects:
        for pid, pending in projects.items():
            lines.append(f"  {pid}: {pending if pending is not None else '未知'} pending")
    lines.append(f"  total {inbox.get('total', 0)} pending")
    return "\n".join(lines)


# ── CLI · 运维读数与受门禁动作 ────────────────────────────────────────

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_DISABLED = 3


def _resolve_root(args: argparse.Namespace) -> dict[str, Any]:
    """``--project`` / ``--root`` → 定位参数（两者都给 ⇒ 用法错误）."""
    project = str(getattr(args, "project", "") or "").strip()
    root = str(getattr(args, "root", "") or "").strip()
    if project and root:
        raise SystemExit("--project 与 --root 只能给一个 · give only one of them")
    if not project and not root:
        raise SystemExit("需要 --project <id> 或 --root <path> · one of them is required")
    return {"project_id": project or None, "root": root or None}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.rollout",
        description="项目知识库灰度：开关 / 指标 / 受门禁动作",
    )
    parser.add_argument("--agent", default="", help="Profile 名（灰度维度，可空）")
    parser.add_argument("--base-dir", default=None, help="配置根覆盖（默认 SHEPHERD_HOME）")
    # 全局参数也要能写在子命令后面（``rollout status --base-dir X``）——
    # 只在根解析器上声明时，argparse 会把子命令之后的选项判成「不认识」。
    # ``SUPPRESS`` 保证子解析器**不覆盖**根解析器已给的值。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--agent", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument(
        "--base-dir", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", parents=[common], help="打印四个开关的生效值")
    status.add_argument("--json", action="store_true", help="输出 JSON")

    metrics = sub.add_parser("metrics", parents=[common], help="打印灰度指标快照")
    metrics.add_argument("--days", type=int, default=1, help="窗口天数（默认 1）")
    metrics.add_argument(
        "--project", action="append", default=[], help="项目 id（可重复；用于 inbox 积压）"
    )
    metrics.add_argument("--metrics-dir", default=None, help="指标目录覆盖")
    metrics.add_argument("--runtime-db", default=None, help="runtime.db 覆盖")
    metrics.add_argument("--json", action="store_true", help="输出 JSON")

    search = sub.add_parser(
        "search", parents=[common], help="知识库检索（受 knowledge.enabled 门禁）"
    )
    search.add_argument("--query", required=True, help="检索词（字面匹配）")
    search.add_argument("--project", default="", help="项目 id")
    search.add_argument("--root", default="", help="知识库根目录（与 --project 二选一）")
    search.add_argument("--limit", type=int, default=20, help="结果条数上限")
    search.add_argument("--json", action="store_true", help="输出 JSON")

    curate = sub.add_parser(
        "curate", parents=[common], help="整理一轮（受 curator.enabled 门禁）"
    )
    curate.add_argument("--project", default="", help="项目 id")
    curate.add_argument("--root", default="", help="知识库根目录（与 --project 二选一）")
    curate.add_argument("--trigger", default="batch", choices=("batch", "issue-closed"))
    curate.add_argument("--dry-run", action="store_true", help="只算不写")
    curate.add_argument("--json", action="store_true", help="输出 JSON")

    scaffold = sub.add_parser(
        "scaffold", parents=[common], help="建知识库（受 knowledge.enabled 门禁）"
    )
    scaffold.add_argument("--project", required=True, help="项目 id（必须已存在）")
    scaffold.add_argument("--confirm", action="store_true", help="确认副作用（必需）")
    scaffold.add_argument("--git-remote", default=None, help="登记的 remote（不推）")
    scaffold.add_argument("--vault-name", default=None, help="Obsidian vault 名")
    scaffold.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口 · 退出码：0 成功 / 2 用法或库错误 / 3 开关未开."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    agent = str(getattr(args, "agent", "") or "")
    base_dir = getattr(args, "base_dir", None)

    if args.command == "status":
        data = flags_status(agent=agent, base_dir=base_dir)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for dotted, value in data.items():
                print(f"{dotted:32s} {'on' if value else 'off'}")
        return EXIT_OK

    if args.command == "metrics":
        data = snapshot(
            days=args.days,
            project_ids=args.project,
            agent=agent,
            base_dir=base_dir,
            metrics_dir=args.metrics_dir,
            runtime_db=args.runtime_db,
        )
        print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else render_text(data))
        return EXIT_OK

    if args.command == "search":
        located = _resolve_root(args)
        result = search_knowledge(
            args.query,
            limit=args.limit,
            agent=agent,
            base_dir=base_dir,
            **located,
        )
        if not result["enabled"]:
            print(
                "knowledge.enabled 未开 ⇒ 不检索 · knowledge is disabled; nothing searched",
                file=sys.stderr,
            )
            return EXIT_DISABLED
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
              "\n".join(f"{hit['path']}:{hit['line']}  {hit['snippet']}" for hit in result["hits"])
              or "(no hits)")
        return EXIT_OK

    if args.command == "curate":
        located = _resolve_root(args)
        result = curate_knowledge(
            trigger=args.trigger,
            dry_run=args.dry_run,
            agent=agent,
            base_dir=base_dir,
            **located,
        )
        if not result["enabled"]:
            print(
                "curator.enabled 未开 ⇒ 不整理（收件箱只进不出）· curation is disabled",
                file=sys.stderr,
            )
            return EXIT_DISABLED
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
              f"trigger={result.get('trigger')} merged={result.get('merged')} "
              f"rejected={result.get('rejected')} failed={result.get('failed')} "
              f"skipped={result.get('skipped_reason') or '-'}")
        return EXIT_OK

    if args.command == "scaffold":
        result = scaffold_knowledge(
            args.project,
            confirmed=args.confirm,
            git_remote=args.git_remote,
            vault_name=args.vault_name,
            agent=agent,
            base_dir=base_dir,
        )
        if not result["enabled"]:
            print(
                "knowledge.enabled 未开 ⇒ 不建知识库 · knowledge is disabled",
                file=sys.stderr,
            )
            return EXIT_DISABLED
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
              f"created_dir={result.get('created_dir')} "
              f"files={len(result.get('created_files') or ())} "
              f"git_initialized={result.get('git_initialized')} "
              f"committed={result.get('committed')} path={result.get('repo_path')}")
        return EXIT_OK

    raise SystemExit(EXIT_USAGE)


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
