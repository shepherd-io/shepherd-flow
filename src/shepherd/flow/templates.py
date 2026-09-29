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


def resolve_flow_phases(flow_name: str | None) -> list[tuple[str, str]]:
    """解析 Flow 的阶段模板 · Resolve phase template for a flow.

    Returns:
        [(phase_title, description), ...]，按模板顺序。未知 Flow / 无模板 → []。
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
                return [
                    (clean_phase_title(step.name), step.action)
                    for step in template.steps
                    if step.name
                ]
        except Exception as exc:
            print(
                f"[flow-templates] SKILL.md parse failed for {flow_clean}: {exc}; "
                "falling back to hardcoded template",
                flush=True,
            )

    return list(_FALLBACK_PHASES.get(flow_clean, []))


def create_phases_for_flow(story_id: str, flow_name: str) -> list[FlowPhase]:
    """按 Flow 模板为 Story 创建 Phase · Create phases from a flow template.

    复用入口：story(action='create', flow=...) 与 Gateway 自动建 Story（_ensure_story）都走这里。
    未知 Flow / 无模板 → 不创建（返回空列表），调用方按裸 Story 处理。

    Returns:
        已创建的 FlowPhase 列表（按 sequence 升序）。
    """
    ensure_schema()
    phases = resolve_flow_phases(flow_name)
    created: list[FlowPhase] = []
    for seq, (phase_title, _desc) in enumerate(phases, start=1):
        created.append(create_phase(story_id=story_id, title=phase_title, sequence=seq))
    return created
