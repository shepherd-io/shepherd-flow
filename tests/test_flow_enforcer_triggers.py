"""Flow 触发词修正测试 — Trigger phrase regression tests.

覆盖 3 处触发词修正（flow_enforcer.py _RULES）:
1. shared-memory-write-flow: 去掉裸「共享记忆」→ 读写单命中
2. memory-confirm-flow: 「确认这条记忆」灵活匹配
3. kanban-create-task-flow: 「帮我建个看板任务」口语覆盖

背景: Flow 命名统一 (t_xxxxxxxx, commit xxxxxxx) review 发现触发词问题。
验收标准见任务 body。
"""

from __future__ import annotations

from shepherd.gateway.flow_enforcer import Action, FlowEnforcer


def _run_flows(text: str) -> list[str]:
    """返回文本命中的所有 RUN_FLOW 目标（按规则定义顺序）。"""
    enforcer = FlowEnforcer()
    return [fm.rule.target for fm in enforcer.scan(text) if fm.rule.action == Action.RUN_FLOW]


# ── ① 共享记忆读写单命中 · Shared-memory read/write single-hit ──────────────

class TestSharedMemorySingleHit:
    def test_query_shared_memory_read_only(self):
        """「查一下共享记忆」→ 仅 shared-memory-read-flow（不再双命中 write）。"""
        assert _run_flows("查一下共享记忆") == ["shared-memory-read-flow"]

    def test_write_shared_memory_write_only(self):
        """「把这条写入共享记忆」→ 仅 shared-memory-write-flow（不再叠 coding-flow 的「写」）。"""
        assert _run_flows("把这条写入共享记忆") == ["shared-memory-write-flow"]

    def test_record_to_shared_memory_write_only(self):
        """「记录到共享记忆」→ shared-memory-write-flow（新触发词分支）。"""
        assert _run_flows("记录到共享记忆") == ["shared-memory-write-flow"]

    def test_bare_shared_memory_does_not_trigger(self):
        """裸「共享记忆」→ 不触发任何 RUN_FLOW（write 已去掉裸词）。"""
        assert _run_flows("共享记忆") == []

    def test_write_shared_memory_library_known_duplicate(self):
        """「写一个共享内存的库」→ coding+write 双命中（已知边界）。

        `写.*共享` 保留动作类触发词（任务指定），编程语境「写共享内存库」
        会被误导航到记忆写入 flow。双命中时 run_feishu 反问用户选择流程，
        用户可澄清为 coding-flow —— 接受此边界（既有行为，非本次回归）。
        规则顺序语义已改为 priority 降序（design ）：coding-flow
        （核心 90-100）先于 shared-memory-write-flow（一般 10-20）。
        """
        flows = _run_flows("写一个共享内存的库")
        assert flows == ["coding-flow", "shared-memory-write-flow"]


# ── ② memory-confirm-flow 灵活匹配 · Flexible confirm matching ─────────────

class TestMemoryConfirm:
    def test_confirm_this_memory(self):
        """「确认这条记忆」→ memory-confirm-flow（原触发词未覆盖）。"""
        assert _run_flows("确认这条记忆") == ["memory-confirm-flow"]

    def test_confirm_memory_verb_first(self):
        """「确认一下这条记忆」→ memory-confirm-flow。"""
        assert _run_flows("确认一下这条记忆") == ["memory-confirm-flow"]

    def test_this_memory_lock(self):
        """「这条记忆锁定」→ memory-confirm-flow（「这条.*记忆」分支，限 0-3 字）。"""
        assert _run_flows("这条记忆锁定") == ["memory-confirm-flow"]

    def test_this_memory_with_short_phrase(self):
        """「这条临时记忆确认」→ memory-confirm-flow（中间 ≤3 字）。"""
        assert _run_flows("这条临时记忆确认") == ["memory-confirm-flow"]

    def test_this_memory_too_far_does_not_leak(self):
        """「把这条写入共享记忆」中间 4 字 → 不命中「这条.{0,3}记忆」分支。

        回归防护：`这条.*记忆` 的 `.*` 贪婪匹配曾让 write 场景误命中
        memory-confirm-flow（三命中）。收紧为 {0,3} 后消除。
        """
        assert "memory-confirm-flow" not in _run_flows("把这条写入共享记忆")


# ── ③ kanban-create-task-flow 口语覆盖 · Colloquial kanban task creation ──

class TestKanbanCreateTask:
    def test_help_me_create_kanban_task(self):
        """「帮我建个看板任务」→ kanban-create-task-flow（原触发词未覆盖「建个」）。"""
        assert _run_flows("帮我建个看板任务") == ["kanban-create-task-flow"]

    def test_create_kanban_task(self):
        """「创建一个看板任务」→ 仅 kanban-create-task-flow（不叠 coding 的「创建」）。"""
        assert _run_flows("创建一个看板任务") == ["kanban-create-task-flow"]

    def test_new_kanban_task(self):
        """「新建一个看板任务」→ 仅 kanban-create-task-flow。"""
        assert _run_flows("新建一个看板任务") == ["kanban-create-task-flow"]

    def test_kanban_task_bare(self):
        """「看板任务」→ kanban-create-task-flow（新触发词分支）。"""
        assert _run_flows("看板任务") == ["kanban-create-task-flow"]

    def test_assign_task_to_kanban(self):
        """「分配任务到看板」→ kanban-create-task-flow（既有分支保持）。"""
        assert _run_flows("分配任务到看板") == ["kanban-create-task-flow"]


# ── ④ create-agent / migrate-agent flow 触发 · Agent lifecycle flows ──
# 拆分自 agent-migration-to-shepherd（capability → process 拆分）；资产层迁移后
# 补声明 frontmatter triggers（触发词按各自 SKILL.md 触发场景原句提取）。

class TestAgentLifecycleFlows:
    def test_create_agent_flow_hits(self):
        """「新建一个智能体」→ create-agent-flow（唯一命中，不叠 coding 的「创建」无此句）。"""
        assert _run_flows("新建一个智能体") == ["create-agent-flow"]

    def test_create_agent_flow_new_sheep(self):
        """「帮我创建一只新羊」→ create-agent-flow 命中（coding 的「创建」同句亦命中 → 双命中反问，
        用户可澄清为创建 agent —— 比旧行为唯一导航到 coding-flow 更准确）。"""
        flows = _run_flows("帮我创建一只新羊")
        assert "create-agent-flow" in flows
        assert flows[0] == "coding-flow"  # priority 95 > 17，列表序仍 coding 在前（已知边界）

    def test_create_agent_flow_mixed_zh_en(self):
        """「新建一个 agent」→ create-agent-flow（SKILL 描述原句：创建/新建 … agent）。"""
        assert _run_flows("帮我新建一个 agent 来做翻译") == ["create-agent-flow"]

    def test_migrate_agent_flow_hits(self):
        """「把 Hermes agent 迁移到 Shepherd」→ migrate-agent-flow。"""
        assert _run_flows("把 Hermes agent 迁移到 Shepherd") == ["migrate-agent-flow"]

    def test_migrate_agent_flow_move_home(self):
        """「搬家到牧羊人」→ migrate-agent-flow。"""
        assert _run_flows("搬家到牧羊人") == ["migrate-agent-flow"]

    def test_plain_database_migration_does_not_leak(self):
        """「帮我迁移数据库」→ 不触发 migrate-agent-flow（专属词需 agent/牧羊人 上下文）。"""
        assert "migrate-agent-flow" not in _run_flows("帮我迁移数据库")


# ── 回归 · Regression：coding-flow 触发词未被破坏 ─────────────────────────

class TestCodingFlowRegression:
    def test_write_python_script(self):
        """「写一个 Python 脚本」→ coding-flow（裸「写」保留）。"""
        assert _run_flows("写一个 Python 脚本") == ["coding-flow"]

    def test_write_shared_memory_library_code(self):
        """「写一个共享内存的库」→ coding-flow 仍在（负向 lookahead 只排除「写入共享」动作）。"""
        flows = _run_flows("写一个共享内存的库")
        assert "coding-flow" in flows

    def test_create_feishu_doc_known_duplicate(self):
        """「创建一个飞书文档」→ coding + create-feishu-doc 双命中（已知边界）。

        同 test_write_shared_memory_library_known_duplicate：priority 语义下
        coding-flow 先列出，反问时用户可澄清为 create-feishu-doc-flow。
        """
        flows = _run_flows("创建一个飞书文档")
        assert flows == ["coding-flow", "create-feishu-doc-flow"]
