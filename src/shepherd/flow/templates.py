"""Flow 模板 → Phase 生成 · Flow template → Phase creation.

统一从 SKILL.md PROCESS_STEPS 解析 Flow 的阶段模板（标题 + 动作描述），
供 story 工具（action='create'）与 Gateway 自动建 Story（_ensure_story）复用，
避免两处各自实现导致模板漂移。

Design:
- 单一事实源 = 各 Flow 的 SKILL.md 内嵌 `<!-- PROCESS_STEPS_BEGIN -->` 块
  （ProcessEngine 读取同一来源，Phase 与执行步骤天然一致）
- 回退 = 硬编码模板（仅当 SKILL.md 缺失/解析失败时兜底）
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from .db import FlowPhase, create_phase, ensure_schema
from ..paths import get_skills_dir, get_user_skills_dir

# ── Flow SKILL.md 搜索目录 · Flow SKILL.md search dirs ──────────────
# 与 flow_enforcer._load_flow_from_skill_md 保持一致：用户级覆盖优先，框架级兜底。
FLOW_SKILL_DIRS: list[str] = [
    get_user_skills_dir(),
    get_skills_dir(),
]

# ── 硬编码回退模板 · Hardcoded fallback templates ────────────────────
# 仅当 SKILL.md 缺失或解析失败时使用；正常情况下 SKILL.md 是唯一事实源。
_FALLBACK_PHASES: dict[str, list[tuple[str, str]]] = {
    "coding-flow": [
        ("Phase 1 — 对齐 · Align", "向用户提问需求 → 研究代码 → 等用户确认"),
        ("Phase 2 — 规划 · Plan", "基于上下文写 PRD → 用户审阅"),
        ("Phase 3 — 分解 · Decompose", "读 PRD → 拆成垂直切片 → 用 todo 创建任务列表"),
        ("Phase 4 — 实现 · Implement", "TDD 循环：RED → GREEN → REFACTOR 逐个切片"),
        ("Phase 5 — 交接 · Handoff", "全量测试 → 交接文档 → 标记完成"),
    ],
}


def clean_phase_title(name: str) -> str:
    """清理 SKILL.md 步骤标题为 Phase 标题 · Clean step title → phase title.

    - 剥掉 ``Step N: `` 前缀（与 DB 中 sequence 字段冗余，避免「Step 1: 1. xxx」）
    - 剥掉尾部全角括号 ``（...）`` 设计注解（如 coding-flow 的「（grill-with-docs）」、
      「（to-prd）」——这些是实现细节，不是用户可见的阶段名）
    """
    title = (name or "").strip()
    title = re.sub(r"^Step\s+\d+\s*[：:]\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"（[^）]*）\s*$", "", title).strip()
    return title


def _find_skill_md(flow_name: str) -> str | None:
    """在 FLOW_SKILL_DIRS 中查找 flow 的 SKILL.md 路径。"""
    for base in FLOW_SKILL_DIRS:
        skill_path = os.path.join(base, flow_name, "SKILL.md")
        if os.path.isfile(skill_path):
            return skill_path
    return None


def resolve_flow_phase_specs(flow_name: str | None) -> list[dict[str, Any]]:
    """解析 Flow 的阶段模板（含步骤依赖）· Resolve phase specs for a flow.

    比 :func:`resolve_flow_phases` 多给两样东西：``key``（步骤 id，用于引用）
    与 ``depends_on``（步骤声明的前置步骤 id —— 036 · 阶段 3 的「阶段生成时写入
    依赖」靠它；模板没声明就为空，生成时也就没有边，老行为不变）。

    Returns:
        ``[{"key", "title", "description", "depends_on"}, ...]``，按模板顺序。
        未知 Flow / 无模板 → ``[]``。
    """
    flow_clean = (flow_name or "").lower().strip()
    if not flow_clean:
        return []

    skill_path = _find_skill_md(flow_clean)
    if skill_path:
        try:
            from shepherd.process.template import parse_template_from_skill_md
            template = parse_template_from_skill_md(skill_path)
            if template.steps:
                step_ids = {str(step.id or "") for step in template.steps if step.id}
                specs: list[dict[str, Any]] = []
                for index, step in enumerate(template.steps, start=1):
                    if not step.name:
                        continue
                    specs.append(
                        {
                            "key": str(step.id or f"step-{index}"),
                            "title": clean_phase_title(step.name),
                            "description": step.action,
                            "depends_on": [
                                str(dep)
                                for dep in (step.depends_on or [])
                                if str(dep) in step_ids
                            ],
                        }
                    )
                return specs
        except Exception as exc:
            print(
                f"[flow-templates] SKILL.md parse failed for {flow_clean}: {exc}; "
                "falling back to hardcoded template",
                flush=True,
            )

    return [
        {
            "key": f"step-{index}",
            "title": title,
            "description": description,
            "depends_on": [],
        }
        for index, (title, description) in enumerate(
            _FALLBACK_PHASES.get(flow_clean, []), start=1
        )
    ]


# ── Gate 声明解析 · Gate declaration resolution ─────────────────────────
# 空列表有两种含义（没声明 / 读不出来）；解析状态是一等输出，读侧据此决定是否 fail closed。
# 依据: docs/design/work-item-status-and-roles.md §8.4

#: 解析成功（模板在、frontmatter 可读）。
GATES_STATUS_OK = "ok"
#: 模板文件不存在。
GATES_STATUS_MISSING = "missing"
#: frontmatter 读不出来 / 不是映射。
GATES_STATUS_UNPARSABLE = "unparsable"
#: 绑定时摘要与磁盘模板不一致（那一版已不可反查）。
GATES_STATUS_DIGEST_MISMATCH = "digest_mismatch"

GATES_STATUSES: tuple[str, ...] = (
    GATES_STATUS_OK,
    GATES_STATUS_MISSING,
    GATES_STATUS_UNPARSABLE,
    GATES_STATUS_DIGEST_MISMATCH,
)


def _read_frontmatter(flow_name: str | None) -> tuple[str, str, dict[str, Any] | None]:
    """读模板 frontmatter ⇒ ``(status, content, front)``；读不出来与没声明不合并。"""
    flow_clean = (flow_name or "").lower().strip()
    if not flow_clean:
        return (GATES_STATUS_MISSING, "", None)
    path = _find_skill_md(flow_clean)
    if not path:
        return (GATES_STATUS_MISSING, "", None)
    try:
        with open(path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return (GATES_STATUS_MISSING, "", None)
    if not content.startswith("---"):
        return (GATES_STATUS_UNPARSABLE, content, None)
    parts = content.split("---", 2)
    if len(parts) < 3:
        return (GATES_STATUS_UNPARSABLE, content, None)
    try:
        import yaml

        front = yaml.safe_load(parts[1].strip()) or {}
    except Exception:  # noqa: BLE001 - 坏 frontmatter ⇒ 判不了（不猜）
        return (GATES_STATUS_UNPARSABLE, content, None)
    if not isinstance(front, dict):
        return (GATES_STATUS_UNPARSABLE, content, None)
    return (GATES_STATUS_OK, content, front)


def _parse_gate_declarations(front: dict[str, Any]) -> list[dict[str, Any]]:
    """frontmatter ⇒ ``[{"key", "gate_kind", "phase"}]``（按声明顺序，去重）。"""
    contract = front.get("process_contract")
    raw = contract.get("gates") if isinstance(contract, dict) else None
    if raw is None:
        raw = front.get("gates")
    if not isinstance(raw, (list, tuple)):
        return []

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            key, kind, phase = item, "integration_acceptance", ""
        elif isinstance(item, dict):
            key = str(item.get("key") or item.get("gate_key") or "").strip()
            kind = str(item.get("gate_kind") or item.get("kind") or "integration_acceptance")
            phase = str(item.get("phase") or "").strip()
        else:
            continue
        key = str(key or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        kind = kind if kind in ("integration_acceptance", "review") else "integration_acceptance"
        out.append({"key": key, "gate_kind": kind, "phase": phase})
    return out


def resolve_flow_gates_snapshot(flow_name: str | None) -> dict[str, Any]:
    """绑定时刻的 Gate 声明快照 ⇒ ``{"status", "gates"}``。

    ``status='ok'`` 时 ``gates`` 是当时的声明（可为空 = 该 Flow 无联调 Gate）；
    其余状态 ``gates`` 恒空，调用方必须 fail closed。只有这里读磁盘模板。
    """
    status, _content, front = _read_frontmatter(flow_name)
    if status != GATES_STATUS_OK or front is None:
        return {"status": status, "gates": []}
    return {"status": GATES_STATUS_OK, "gates": _parse_gate_declarations(front)}


def resolve_flow_gates(flow_name: str | None) -> list[dict[str, Any]]:
    """Flow 模板声明的联调 Gate（``process_contract.gates``）· Declared gates.

    声明形态（frontmatter，``process_contract.gates`` 优先，顶层 ``gates`` 兜底）::

        process_contract:
          gates:
            - integration-acceptance        # 字符串 = 联调门禁
            - key: qa-regression            # 或显式对象
              gate_kind: integration_acceptance
              phase: 需求验收

    Returns:
        ``[{"key", "gate_kind", "phase"}, ...]``（按声明顺序，去重）。
        模板缺失 / 没声明 / frontmatter 坏 ⇒ ``[]``。

    口径：Gate 声明属于 Flow（方法层），不属于生命周期；这里只读模板文件，
    不落库。模板没声明 ⇒ 该 Flow 没有联调 Gate（进 ``resolved`` 空真放行）。
    """
    return list(resolve_flow_gates_snapshot(flow_name)["gates"])


def resolve_flow_task_role_key(flow_name: str | None) -> str:
    """Flow 模板声明的 Task 角色 key（0.6.0 · #407 M2 扩展点）· Declared task role.

    声明形态（frontmatter，``process_contract.task_role`` 优先，顶层 ``task_role`` 兜底）::

        process_contract:
          task_role: reviewer

    Returns:
        声明值（原样，未校验 / 未归一）；模板缺失 / 没声明 / frontmatter 坏 ⇒ 空串
        —— 调用方（:func:`shepherd.flow.task_roles.resolve_task_role_key`）回落内置
        默认 ``handler``。**当前所有内置 Flow 模板都没有这个字段**；业务线定义同样
        没有 role 字段（它只决定骨架 flow，见 ``business_line.py``）⇒ 默认 ``handler``。
    """
    status, _content, front = _read_frontmatter(flow_name)
    if status != GATES_STATUS_OK or front is None:
        return ""
    contract = front.get("process_contract")
    raw = contract.get("task_role") if isinstance(contract, dict) else None
    if raw is None:
        raw = front.get("task_role")
    return str(raw or "").strip()


def resolve_template_gates_at(flow_name: str | None, digest: str) -> dict[str, Any]:
    """按绑定时摘要反查当时的声明（仅无快照列的老行走这条）。

    摘要逐字相等才认「这就是那一版」；模板改过 / 缺失 / 解析失败均返回不可解析状态。
    """
    want = str(digest or "").strip()
    if not want:
        return {"status": GATES_STATUS_MISSING, "gates": [], "digest": ""}
    status, content, front = _read_frontmatter(flow_name)
    if status != GATES_STATUS_OK or front is None:
        return {"status": status, "gates": [], "digest": ""}
    current = template_digest(content)
    if current != want:
        return {"status": GATES_STATUS_DIGEST_MISMATCH, "gates": [], "digest": current}
    return {
        "status": GATES_STATUS_OK,
        "gates": _parse_gate_declarations(front),
        "digest": current,
    }


def resolve_flow_phases(flow_name: str | None) -> list[tuple[str, str]]:
    """解析 Flow 的阶段模板 · Resolve phase template for a flow.

    Returns:
        [(phase_title, description), ...]，按模板顺序。未知 Flow / 无模板 → []。
    """
    return [
        (spec["title"], spec["description"])
        for spec in resolve_flow_phase_specs(flow_name)
    ]


# ── 模板快照（实例固定模板版本）· Template snapshot at bind time ────────────
#
# 🔴 为什么要快照：模板是**持续演化的资产**（§3.3）。若 Story 读的是「此刻的模板」，
#    模板一改，进行中的 Story 语义就静默变了，且无从追溯「当时是哪一版」。
#    所以**绑定那一刻**把 version + 内容摘要写进 ``issue_flow_bindings`` 行
#    （迁移 031），之后模板怎么改都不回写老 Story。
# 🔴 快照只在写侧算一次：读侧**绝不**现算冒充快照（那正是需求里说的坑）。


def normalize_template_text(text: str) -> str:
    """模板内容的规范化形态 —— digest 的唯一输入口径。

    - 换行统一为 ``\\n``（CRLF / CR → LF）：同一模板在 Windows 检出不该换摘要
    - 每行去尾部空白（编辑器/保存器差异不该换摘要）
    - 去掉尾部空行，末尾保留**恰好一个** ``\\n``
    - 不折叠行内空白、不改大小写：模板内容本身有语义

    ⚠️ 改这里等于改 digest 口径 —— 已绑定的行不会重算（历史事实），新旧行将不可比。
       要动先写迁移说明。
    """
    unified = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in unified.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def template_digest(text: str) -> str:
    """规范化内容的 sha256（小写十六进制）· sha256 of the normalized content."""
    return hashlib.sha256(normalize_template_text(text).encode("utf-8")).hexdigest()


def _declared_version(content: str) -> str:
    """模板声明的版本；未声明 ⇒ 空串（不编造）。

    口径：``process_contract.generates_flow.version``（与
    ``process.template.parse_template_from_skill_md`` 同源），退到顶层 ``version``。
    """
    if not content.startswith("---"):
        return ""
    parts = content.split("---", 2)
    if len(parts) < 3:
        return ""
    try:
        import yaml

        front = yaml.safe_load(parts[1].strip()) or {}
    except Exception:  # noqa: BLE001 - 坏 frontmatter ⇒ 版本未知，不猜
        return ""
    if not isinstance(front, dict):
        return ""
    contract = front.get("process_contract")
    flow_meta = contract.get("generates_flow") if isinstance(contract, dict) else None
    version = flow_meta.get("version") if isinstance(flow_meta, dict) else None
    return str(version or front.get("version") or "").strip()


def resolve_template_snapshot(flow_name: str | None) -> tuple[str, str]:
    """绑定时刻的模板快照 · Snapshot of the template **in force right now**.

    Returns:
        ``(version, digest)``：
        - ``version`` — 模板声明的版本（无声明 ⇒ 空串）
        - ``digest``  — 模板文件规范化内容的 sha256（:func:`template_digest`）
        - 模板文件不存在 / 读不出来 ⇒ ``("", "")``（「没有模板可固定」，不伪造摘要）
    """
    flow_clean = (flow_name or "").lower().strip()
    if not flow_clean:
        return ("", "")
    path = _find_skill_md(flow_clean)
    if not path:
        return ("", "")
    try:
        with open(path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError as exc:
        print(
            f"[flow-templates] template snapshot unreadable for {flow_clean}: {exc}; "
            "recording no snapshot",
            flush=True,
        )
        return ("", "")
    return (_declared_version(content), template_digest(content))


def _write_template_edges(
    story_id: str, specs: list[dict[str, Any]], created: list[FlowPhase]
) -> list[dict[str, Any]]:
    """按模板声明的前置步骤写 ``depends_on`` 边（036 · 阶段 3）。

    ⚠️ 模板是**可编辑资产**，写法可能有错：单条边写不进去（成环 / 引用不存在）
    只告警跳过，**不回滚已建好的 Story/Phase** —— 结构与图相比，结构是可执行的，
    图只是偏序提示；把「模板写错」升级成「建不出 Story」不是这里的收益。
    """
    from . import db as flow_db

    index_of = {
        str(spec.get("key") or ""): position
        for position, spec in enumerate(specs)
        if spec.get("key")
    }
    written: list[dict[str, Any]] = []
    for position, spec in enumerate(specs):
        for dep_key in spec.get("depends_on") or []:
            source = index_of.get(str(dep_key))
            if source is None or source == position:
                continue
            try:
                written.append(
                    flow_db.record_phase_edge(
                        story_id, created[source].id, created[position].id
                    )
                )
            except flow_db.FlowPhaseGraphError as exc:
                print(
                    f"[flow-templates] phase edge rejected story={story_id} "
                    f"{dep_key}->{spec.get('key')}: {exc}",
                    flush=True,
                )
    return written


def create_phases_for_flow(story_id: str, flow_name: str) -> list[FlowPhase]:
    """按 Flow 模板为 Story 创建 Phase（+ 模板声明的阶段依赖）· Create phases from a flow template.

    复用入口：story(action='create', flow=...) 与 Gateway 自动建 Story（_ensure_story）都走这里。
    未知 Flow / 无模板 → 不创建（返回空列表），调用方按裸 Story 处理。

    Returns:
        已创建的 FlowPhase 列表（按 sequence 升序）。
    """
    ensure_schema()
    specs = resolve_flow_phase_specs(flow_name)
    created: list[FlowPhase] = []
    for seq, spec in enumerate(specs, start=1):
        created.append(
            create_phase(story_id=story_id, title=spec["title"], sequence=seq)
        )
    if created:
        _write_template_edges(story_id, specs, created)
    return created
