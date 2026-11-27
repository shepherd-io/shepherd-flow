"""静态编排 — 一条任务由多个智能体接力完成。

对应 ``docs/design/scheduling.md`` §五（多智能体协作）+ §五 5.2（产物传递规范）。

**复用现有机制，不新建机制**（§五 5.1）：

- **看板**（``kanban.data``）承载每一步任务与承接者
- **父子委派**（``cron.delegate.delegate_task``）同步等待每一步结果
- **Story**（``cron.issue_carrier``）承载跨步骤/跨执行的阶段与结论

依赖由**看板父任务关系**表达：第 N 步的任务以第 N-1 步的任务为父；执行顺序为定义顺序
（静态编排 —— 步骤与承接者在任务定义时确定，§五 5.3）。

**产物传递规范**（§五 5.2「传什么、放哪」）：

- **传什么**：上一步的结论（``summary``）+ 结构化产物（``metadata``，含产出物路径）+
  看板任务 id
- **放哪**：
  1. 下一步任务的**正文**（主通道 —— 接手方开工即可见，无需跨系统查询）
  2. **Story 状态**（进度日志 —— 跨执行、跨接手方的延续通道；由 Story 载体写回）
  3. **文件**（只传路径不复制内容，接手方按路径读取）
- **缺失怎么办**：正文显式标注「上游产物缺失」并给出上一步任务 id，让接手方显式失败
  或显式降级，而不是自行猜测（这就是「第一步的分析到第二步找不到」的防护）

**不在本批**：动态编排（运行时由当前智能体决定下一步交给谁，§五 5.3）—— 委派 + 看板 +
Story 同一套机制即可承载，但依赖智能体判断的稳定性，作为后续演进。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from . import delegate as _delegate

logger = logging.getLogger("shepherd.cron.orchestration")

# 委派轮询间隔（秒）。生产用 delegate 默认值；验收/测试可调小以缩短等待。
DELEGATE_POLL_SECONDS = _delegate.DEFAULT_POLL_INTERVAL

# 步骤数上限：静态编排是「稳定流程」的表达，不是通用工作流引擎
MAX_STEPS = 12

# 步骤字段白名单（声明式 —— 未知字段即报错，避免拼写错误被静默忽略）
STEP_FIELDS = ("title", "assignee", "body", "timeout_seconds")


class StepFailed(RuntimeError):
    """某一步失败/阻塞/超时 —— 带步骤定位与 Story 背景，供失败可分析（§2.3）。"""


# ── 声明解析与校验 ────────────────────────────────────────

def parse_steps(raw: Any) -> list[dict[str, Any]]:
    """解析任务定义里的 steps 声明（JSON 字符串 / 已解析列表）。非法 → 空列表。

    严格解析用于任务创建/修改（:func:`validate_steps`）；本函数用于执行路径，
    声明非法在入库前已被拦下，此处只需宽容地返回空列表。
    """
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(data, list):
        return []
    steps = [s for s in data if isinstance(s, dict) and str(s.get("title") or "").strip()]
    return steps


def validate_steps(raw: Any, *, participation: str) -> str | None:
    """校验静态编排声明（任务定义时），返回规范化后的 JSON 字符串（或 None）。

    Raises:
        CronError: 声明非法 —— 不入库。
    """
    from .storage import CronError

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if participation not in ("hybrid", "agent"):
        raise CronError(
            "只有智能体参与的任务可以声明编排步骤 · steps require participation hybrid|agent"
        )
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            raise CronError(f"编排步骤不是合法 JSON · steps must be JSON: {exc}") from exc
    else:
        data = raw
    if not isinstance(data, list) or not data:
        raise CronError("编排步骤必须是非空数组 · steps must be a non-empty array")
    if len(data) > MAX_STEPS:
        raise CronError(f"编排步骤过多（上限 {MAX_STEPS}）· too many steps: {len(data)}")

    normalized: list[dict[str, Any]] = []
    for idx, step in enumerate(data, start=1):
        if not isinstance(step, dict):
            raise CronError(f"第 {idx} 步不是对象 · step {idx} must be an object")
        unknown = [k for k in step if k not in STEP_FIELDS]
        if unknown:
            raise CronError(
                f"第 {idx} 步含未知字段 · step {idx} unknown fields: {', '.join(sorted(unknown))} "
                f"(allowed: {', '.join(STEP_FIELDS)})"
            )
        title = str(step.get("title") or "").strip()
        assignee = str(step.get("assignee") or "").strip()
        if not title:
            raise CronError(f"第 {idx} 步缺少标题 · step {idx} requires a title")
        if not assignee:
            raise CronError(f"第 {idx} 步缺少承接者 · step {idx} requires an assignee")
        item: dict[str, Any] = {"title": title, "assignee": assignee}
        body = str(step.get("body") or "").strip()
        if body:
            item["body"] = body
        if step.get("timeout_seconds") is not None:
            try:
                seconds = int(step["timeout_seconds"])
            except (TypeError, ValueError) as exc:
                raise CronError(f"第 {idx} 步超时非法 · step {idx} timeout invalid") from exc
            if seconds <= 0:
                raise CronError(f"第 {idx} 步超时必须为正 · step {idx} timeout must be > 0")
            item["timeout_seconds"] = seconds
        normalized.append(item)
    return json.dumps(normalized, ensure_ascii=False)


# ── 步骤正文（含 Story 背景 + 上游产物）─────────────────────

def build_step_body(
    job: dict[str, Any],
    step: dict[str, Any],
    *,
    index: int,
    total: int,
    story_context: str = "",
    upstream: dict[str, Any] | None = None,
    handoff: dict[str, Any] | None = None,
    story_id: str | None = None,
) -> str:
    """构造某一步的看板任务正文 —— 步骤定位 + Story 背景 + 上游产物（§五 5.2）。"""
    lines = [
        f"🔗 定时任务接力 · Cron relay — 第 {index}/{total} 步「{step.get('title')}」",
        f"- 任务 · Job: `{job.get('id')}` {job.get('name')}",
        f"- 承接者 · Assignee: `{step.get('assignee')}`",
        f"- 归属智能体 · Job owner: `{job.get('owner')}`",
    ]
    if story_id:
        lines.append(f"[story_id: {story_id}]")
    if step.get("body"):
        lines += ["", "## 本步要做的事 · This step", str(step["body"])]

    if story_context:
        lines += ["", story_context]

    if handoff:
        lines += [
            "",
            "## 脚本段交接物 · Script-segment handoff",
            f"- 位置 · Path ({handoff.get('format')}): `{handoff.get('path')}`",
            "```",
            str(handoff.get("content") or "")[:2000],
            "```",
        ]

    lines += ["", "## 上一步产物 · Upstream artifact"]
    if upstream:
        lines += [
            f"- 上一步 · Previous: 第 {upstream.get('step')} 步「{upstream.get('title')}」",
            f"- 看板任务 · Task: `{upstream.get('task_id')}`",
            f"- 结论 · Summary: {upstream.get('summary') or '(无结论 · no summary)'}",
            f"- 结构化产物 · Metadata: {upstream.get('metadata') or '(无 · none)'}",
        ]
        paths = upstream.get("artifacts") or []
        if paths:
            lines.append(f"- 产出物路径 · Artifacts: {', '.join(str(p) for p in paths)}")
            lines.append("（按路径读取文件，框架不复制内容 · read artifacts by path）")
    else:
        lines.append("- （本步是第一步，无上游产物 · first step, no upstream artifact）")
    if index > 1 and not upstream:
        lines.append(
            "⚠️ 上游产物缺失 · upstream artifact missing —— 不要猜测上文；"
            "要么基于本步正文显式降级推进，要么显式失败并说明缺什么。"
        )
    return "\n".join(lines)


# ── 执行（静态编排）─────────────────────────────────────────

async def run_steps(
    job: dict[str, Any],
    steps: list[dict[str, Any]],
    *,
    delegate: Callable[..., Any] | None = None,
    story_context: str = "",
    story_id: str | None = None,
    handoff: dict[str, Any] | None = None,
    run_marker: str = "",
    timeout_seconds: float | None = None,
    poll_interval: float | None = None,
) -> str:
    """按顺序委派各步骤并等待结果，返回聚合结论文本。

    - 每步以「上一步的看板任务」为父（依赖由看板父任务关系表达）
    - 每步的正文带上一步的产物（§五 5.2 主通道）
    - 任一步阻塞/超时/失败 → 抛 :class:`StepFailed`（含步骤定位 + Story 背景）

    Args:
        delegate: 委派实现（默认 ``cron.delegate.delegate_task``，测试可注入）
        timeout_seconds: 整轮预算；按剩余时间逐步收敛，避免外层超时把步骤信息吞掉
        poll_interval: 委派轮询间隔

    Raises:
        StepFailed: 任一步未成功完成。
    """
    runner = delegate or _delegate.delegate_task
    poll = _delegate.DEFAULT_POLL_INTERVAL if poll_interval is None else float(poll_interval)
    deadline = time.monotonic() + float(timeout_seconds or 0) if timeout_seconds else None

    total = len(steps)
    upstream: dict[str, Any] | None = None
    records: list[dict[str, Any]] = []
    prev_task_id: str | None = None

    for index, step in enumerate(steps, start=1):
        budget = _remaining(deadline, step)
        body = build_step_body(
            job, step,
            index=index, total=total,
            story_context=story_context,
            upstream=upstream,
            handoff=handoff if index == 1 else None,
            story_id=story_id,
        )
        title = f"[cron:{job.get('id')}] 第 {index}/{total} 步 · {step.get('title')}"
        try:
            result = await runner(
                title=title,
                assignee=str(step.get("assignee")),
                body=body,
                parent_task_id=prev_task_id,
                timeout_seconds=budget,
                poll_interval=poll,
            )
        except _delegate.DelegationBlocked as exc:
            raise StepFailed(
                _failure_text(job, index, total, step, "被阻塞 · blocked", str(exc.reason or exc),
                              story_context=story_context, upstream=upstream)
            ) from exc
        except _delegate.DelegationTimeout as exc:
            raise StepFailed(
                _failure_text(job, index, total, step, "超时 · timeout", str(exc),
                              story_context=story_context, upstream=upstream)
            ) from exc
        except _delegate.DelegationError as exc:
            raise StepFailed(
                _failure_text(job, index, total, step, "委派失败 · delegation error", str(exc),
                              story_context=story_context, upstream=upstream)
            ) from exc
        except StepFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - 委派链路异常 → 明确失败
            logger.exception("Cron relay 第 %d 步委派异常 · step %d delegate raised", index, index)
            raise StepFailed(
                _failure_text(job, index, total, step, "委派异常 · delegate raised",
                              f"{type(exc).__name__}: {exc}",
                              story_context=story_context, upstream=upstream)
            ) from exc

        record = {
            "step": index,
            "title": step.get("title"),
            "assignee": step.get("assignee"),
            "task_id": result.task_id,
            "status": result.status,
            "summary": result.summary,
            "metadata": result.metadata,
            "artifacts": _artifacts_of(result.metadata),
        }
        records.append(record)
        upstream = record
        prev_task_id = result.task_id
        logger.info(
            "Cron relay %s 第 %d/%d 步完成：%s → %s",
            job.get("id"), index, total, result.task_id, step.get("assignee"),
        )

    return _relay_summary(job, records, run_marker=run_marker)


def _remaining(deadline: float | None, step: dict[str, Any]) -> float:
    """本步可用的委派超时：步骤声明 ∩ 整轮剩余预算。

    只有预算真正耗尽（剩余 ≤ 0）才在开跑前失败；预算很紧时应当**照常派发**，
    由委派层超时报出「第几步 / 谁 / 为什么」——否则「总预算太小」会把步骤定位吞掉，
    失败就退化成一句「预算不够」（违反 §2.3 第 3 条：失败要能定位到阶段）。
    """
    declared = float(step.get("timeout_seconds") or 0) or None
    if deadline is None:
        return declared or float(_delegate.DEFAULT_TIMEOUT)
    left = deadline - time.monotonic()
    if left <= 0:
        raise StepFailed(
            f"整轮预算耗尽（剩余 {left:.1f}s）· relay budget exhausted before step "
            f"「{step.get('title')}」"
        )
    return min(declared, left) if declared else left


def _failure_text(
    job: dict[str, Any],
    index: int,
    total: int,
    step: dict[str, Any],
    kind: str,
    detail: str,
    *,
    story_context: str = "",
    upstream: dict[str, Any] | None = None,
) -> str:
    """失败文本 —— 定位到「第几步 / 谁 / 什么原因 / 上游产物」+ Story 背景（§2.3）。"""
    lines = [
        f"[接力第 {index}/{total} 步「{step.get('title')}」{kind}]",
        f"任务 · Job: {job.get('id')} {job.get('name')}（owner={job.get('owner')}）",
        f"承接者 · Assignee: {step.get('assignee')}",
        f"原因 · Reason: {detail}"[:800],
    ]
    if upstream:
        lines.append(
            f"上游产物 · Upstream: 第 {upstream.get('step')} 步 `{upstream.get('task_id')}` · "
            f"{upstream.get('summary') or '-'}"
        )
    else:
        lines.append("上游产物 · Upstream: （第一步，无上游 · first step）")
    if story_context:
        lines += ["", "Story 背景（失败据此可分析 · failure basis）:", story_context]
    else:
        lines.append(
            "Story 背景 · Story: （本次未启用 Story 载体 —— 无阶段与既往结论可依据）"
        )
    return "\n".join(lines)


def _artifacts_of(metadata: Any) -> list[str]:
    """从步骤的 metadata 提取产出物路径（产物传递的「文件只传路径」约定）。"""
    if not metadata:
        return []
    data = metadata
    if isinstance(metadata, str):
        try:
            data = json.loads(metadata)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    for key in ("artifacts", "changed_files", "path", "handoff"):
        value = data.get(key)
        if isinstance(value, list):
            out.extend(str(v) for v in value)
        elif value:
            out.append(str(value))
    return out


def _relay_summary(job: dict[str, Any], records: list[dict[str, Any]], *, run_marker: str = "") -> str:
    """聚合结论（写回 Story / 投递结果用）。"""
    lines = [
        f"🔗 接力完成 · relay done — {job.get('id')} {job.get('name')}"
        + (f"（{run_marker}）" if run_marker else ""),
        f"步骤 · Steps: {len(records)}",
    ]
    for rec in records:
        lines.append(
            f"- 第 {rec['step']} 步「{rec['title']}」→ `{rec['assignee']}` · "
            f"{rec['task_id']} · {rec['summary'] or '(无结论)'}"
        )
    return "\n".join(lines)
