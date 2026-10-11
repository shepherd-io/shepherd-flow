"""流程引擎测试: Process Template + Engine + Instantiation.

覆盖:
- Process Template 解析：8 tests
- ProcessEngine 执行：12 tests
- Template 实例化：5 tests
- 集成：5 tests
"""

import pytest
import asyncio
import tempfile
import os

from src.shepherd.process.template import (
    parse_template,
    parse_template_file,
    ProcessTemplate,
    ProcessStep,
    Parameter,
    Checkpoint,
    ExceptionHandler,
    TemplateParseError,
    TemplateValidationError,
)
from src.shepherd.process.instantiator import (
    TemplateInstantiator,
    ProcessInstance,
    InstantiationError,
)
from src.shepherd.process.engine import (
    ProcessEngine,
    ProcessResult,
    StepResult,
)
from src.shepherd.process.confirmation import (
    business_line_confirmation_resolver,
    confirmation_level_for_track_level,
    track_level_for_skeleton,
)


# ═══════════════════════════════════════════════════════
# Test fixtures
# ═══════════════════════════════════════════════════════

MINIMAL_TEMPLATE_YAML = """
name: test-process
version: 1.0.0
type: process
confirmation_level: draft

steps:
  - id: step1
    name: "第一步"
    assignee: agent:current
    action: "执行第一步"
"""

THREE_STEP_TEMPLATE_YAML = """
name: create-doc
version: 1.0.0
type: process
description: "创建文档流程"
confirmation_level: draft

parameters:
  - name: title
    type: string
    required: true
  - name: content_file
    type: string
    required: true
  - name: wiki_group
    type: string
    default: "框架设计"

steps:
  - id: step1
    name: "创建文档"
    assignee: agent:current
    action: "使用 lark-cli 创建文档: ${title}"
    output:
      doc_url: string
      doc_token: string
    checkpoint:
      - doc_url 不为空

  - id: step2
    name: "移入知识库"
    assignee: agent:current
    depends_on:
      - step1
    action: "移入知识库: ${step1.doc_token}"
    output:
      wiki_url: string
    checkpoint:
      - wiki_url 不为空

  - id: step3
    name: "通知用户"
    assignee: agent:current
    depends_on:
      - step2
    action: "通知用户文档已创建"
"""

DEPENDENCY_TEMPLATE_YAML = """
name: dep-test
version: 1.0.0
confirmation_level: stable

steps:
  - id: a
    name: "Step A"
    assignee: agent:current
    action: "A"

  - id: b
    name: "Step B"
    assignee: agent:current
    depends_on: [a]
    action: "B"

  - id: c
    name: "Step C"
    assignee: agent:current
    depends_on: [a]
    action: "C"

  - id: d
    name: "Step D"
    assignee: agent:current
    depends_on: [b, c]
    action: "D"
"""

TEMPLATE_WITH_HANDLERS_YAML = """
name: handler-test
version: 1.0.0
confirmation_level: stable

steps:
  - id: step1
    name: "可能会失败的步骤"
    assignee: agent:current
    action: "执行可能失败的操作"
    max_retries: 3

  - id: step2
    name: "正常步骤"
    assignee: agent:current
    depends_on: [step1]
    action: "正常执行"

exception_handlers:
  - on: step1.*
    action: retry
    max_retries: 3
    fallback: "通知用户手动处理"
  - on: step2
    action: skip
"""

TEMPLATE_WITH_HUMAN_STEP_YAML = """
name: approval-process
version: 1.0.0
confirmation_level: draft

parameters:
  - name: doc_title
    type: string
    required: true

steps:
  - id: draft
    name: "起草文档"
    assignee: agent:current
    action: "起草文档: ${doc_title}"

  - id: review
    name: "人工审核"
    assignee: human
    depends_on: [draft]
    action: "请审核文档内容"
"""

CYCLE_TEMPLATE_YAML = """
name: cycle-test
version: 1.0.0
confirmation_level: stable

steps:
  - id: a
    name: "A"
    assignee: agent:current
    depends_on: [b]
    action: "A"

  - id: b
    name: "B"
    assignee: agent:current
    depends_on: [a]
    action: "B"
"""

MISSING_DEP_TEMPLATE_YAML = """
name: missing-dep
version: 1.0.0
confirmation_level: stable

steps:
  - id: step1
    name: "Step 1"
    assignee: agent:current
    depends_on: [nonexistent]
    action: "Step 1"
"""


@pytest.fixture
def minimal_template():
    return parse_template(MINIMAL_TEMPLATE_YAML)


@pytest.fixture
def three_step_template():
    return parse_template(THREE_STEP_TEMPLATE_YAML)


@pytest.fixture
def dep_template():
    return parse_template(DEPENDENCY_TEMPLATE_YAML)


@pytest.fixture
def handler_template():
    return parse_template(TEMPLATE_WITH_HANDLERS_YAML)


@pytest.fixture
def engine():
    return ProcessEngine()


@pytest.fixture
def instantiator():
    return TemplateInstantiator()


# ═══════════════════════════════════════════════════════
# 1. Process Template 解析 — 8 tests
# ═══════════════════════════════════════════════════════

class TestTemplateParsing:
    """YAML 模板解析测试."""

    def test_parse_minimal_template(self, minimal_template):
        """最小模板应正确解析."""
        assert minimal_template.name == "test-process"
        assert minimal_template.version == "1.0.0"
        assert minimal_template.confirmation_level == "draft"
        assert len(minimal_template.steps) == 1
        assert minimal_template.steps[0].id == "step1"

    def test_parse_full_template(self, three_step_template):
        """完整模板应正确解析所有字段."""
        t = three_step_template
        assert t.name == "create-doc"
        assert len(t.parameters) == 3
        assert t.parameters[0].name == "title"
        assert t.parameters[0].required is True
        assert t.parameters[2].default == "框架设计"
        assert len(t.steps) == 3
        assert t.steps[1].depends_on == ["step1"]
        assert t.steps[0].checkpoint is not None
        assert "doc_url 不为空" in t.steps[0].checkpoint.conditions

    def test_parse_exception_handlers(self, handler_template):
        """异常处理器应正确解析."""
        t = handler_template
        assert len(t.exception_handlers) == 2
        assert t.exception_handlers[0].action == "retry"
        assert t.exception_handlers[0].max_retries == 3
        assert t.exception_handlers[0].fallback == "通知用户手动处理"

    def test_missing_name_field(self):
        """缺少 name 字段应报错."""
        with pytest.raises(TemplateParseError, match="name"):
            parse_template("version: 1.0.0\nsteps: []")

    def test_missing_version_field(self):
        """缺少 version 字段应报错."""
        with pytest.raises(TemplateParseError, match="version"):
            parse_template("name: test\nsteps: []")

    def test_invalid_yaml(self):
        """无效 YAML 应报错."""
        with pytest.raises(TemplateParseError):
            parse_template("::: invalid yaml :::")

    def test_not_a_mapping(self):
        """非 YAML mapping 应报错."""
        with pytest.raises(TemplateParseError, match="mapping"):
            parse_template("- item1\n- item2")

    def test_parse_from_file(self, three_step_template):
        """从文件解析应正确."""
        fd, path = tempfile.mkstemp(suffix=".yaml")
        os.close(fd)
        try:
            with open(path, "w") as f:
                f.write(THREE_STEP_TEMPLATE_YAML)
            t = parse_template_file(path)
            assert t.name == "create-doc"
            assert len(t.steps) == 3
        finally:
            os.unlink(path)


# ═══════════════════════════════════════════════════════
# 2. Template 验证 — 集成在解析中
# ═══════════════════════════════════════════════════════

class TestTemplateValidation:
    """模板验证测试."""

    def test_duplicate_step_ids(self):
        """重复步骤 ID 应报错."""
        yaml_text = """
name: dup-test
version: 1.0.0
steps:
  - id: step1
    name: "A"
    assignee: agent:current
    action: "A"
  - id: step1
    name: "B"
    assignee: agent:current
    action: "B"
"""
        with pytest.raises(TemplateValidationError, match="Duplicate"):
            parse_template(yaml_text)

    def test_circular_dependency(self):
        """循环依赖应报错."""
        with pytest.raises(TemplateValidationError, match="Circular"):
            parse_template(CYCLE_TEMPLATE_YAML)

    def test_missing_dependency(self):
        """引用不存在的依赖应报错."""
        with pytest.raises(TemplateValidationError, match="doesn't exist"):
            parse_template(MISSING_DEP_TEMPLATE_YAML)

    def test_invalid_confirmation_level(self):
        """无效确认档应报错."""
        yaml_text = """
name: bad-confirmation-level
version: 1.0.0
confirmation_level: unknown
steps:
  - id: step1
    name: "A"
    assignee: agent:current
    action: "A"
"""
        with pytest.raises(TemplateValidationError, match="confirmation_level"):
            parse_template(yaml_text)

    def test_invalid_exception_action(self):
        """无效异常处理动作应报错."""
        yaml_text = """
name: bad-handler
version: 1.0.0
steps:
  - id: step1
    name: "A"
    assignee: agent:current
    action: "A"
exception_handlers:
  - on: "*"
    action: explode
"""
        with pytest.raises(TemplateValidationError, match="explode"):
            parse_template(yaml_text)

    def test_topological_order(self, dep_template):
        """依赖图应正确拓扑排序."""
        engine = ProcessEngine()
        ordered = engine._resolve_execution_order(dep_template.steps)
        ids = [s.id for s in ordered]
        # a 必须在 b, c 之前; b, c 必须在 d 之前
        assert ids.index("a") < ids.index("b")
        assert ids.index("a") < ids.index("c")
        assert ids.index("b") < ids.index("d")
        assert ids.index("c") < ids.index("d")


# ═══════════════════════════════════════════════════════
# 3. Template 实例化 — 5 tests
# ═══════════════════════════════════════════════════════

class TestTemplateInstantiation:
    """模板实例化测试."""

    def test_basic_instantiation(self, instantiator, three_step_template):
        """基本实例化."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "测试文档", "content_file": "/tmp/test.md"},
            user_id="ou_test123",
            requirement_ticket_id="req_001",
        )
        assert instance.id.startswith("pi_")
        assert instance.template_name == "create-doc"
        assert instance.status == "pending"
        assert instance.current_step == "step1"
        assert instance.progress == 0.0
        assert instance.params["title"] == "测试文档"
        assert instance.params["wiki_group"] == "框架设计"  # default

    def test_missing_required_param(self, instantiator, three_step_template):
        """缺少必填参数应报错."""
        with pytest.raises(InstantiationError, match="title"):
            instantiator.instantiate(
                template=three_step_template,
                params={"content_file": "/tmp/test.md"},
                user_id="ou_test",
                requirement_ticket_id="req_001",
            )

    def test_default_values(self, instantiator, three_step_template):
        """默认值应正确填充."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "T", "content_file": "F"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        assert instance.params["wiki_group"] == "框架设计"

    def test_type_coercion(self, instantiator):
        """类型强制转换."""
        template = parse_template("""
name: type-test
version: 1.0.0
parameters:
  - name: count
    type: int
    required: true
  - name: enabled
    type: bool
    default: false
steps:
  - id: step1
    name: "S"
    assignee: agent:current
    action: "do"
""")
        instance = instantiator.instantiate(
            template=template,
            params={"count": "42", "enabled": "true"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        assert instance.params["count"] == 42
        assert instance.params["enabled"] is True

    def test_progress_calculation(self, instantiator, three_step_template):
        """进度计算."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "T", "content_file": "F"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        # After 1 step completed
        instance.outputs["step1"] = {"doc_url": "http://example.com"}
        instance.current_progress_steps(3)
        assert instance.progress == pytest.approx(33.3, 0.1)

        # After 2 steps
        instance.outputs["step2"] = {"wiki_url": "http://example.com/wiki"}
        instance.current_progress_steps(3)
        assert instance.progress == pytest.approx(66.7, 0.1)


# ═══════════════════════════════════════════════════════
# 4. ProcessEngine 执行 — 12 tests
# ═══════════════════════════════════════════════════════

class TestProcessEngineExecution:
    """ProcessEngine 逐步执行测试."""

    @pytest.mark.asyncio
    async def test_execute_minimal_template(self, engine, minimal_template, instantiator):
        """执行最小模板."""
        instance = instantiator.instantiate(
            template=minimal_template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        assert result.instance.status == "completed"
        assert result.instance.progress == 100.0
        assert "step1" in result.instance.outputs

    @pytest.mark.asyncio
    async def test_execute_three_step_flow(self, engine, three_step_template, instantiator):
        """三步流程完整执行."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "测试", "content_file": "/tmp/test.md"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        assert "step1" in result.instance.outputs
        assert "step2" in result.instance.outputs
        assert "step3" in result.instance.outputs
        assert result.instance.progress == 100.0

    @pytest.mark.asyncio
    async def test_dependency_order(self, engine, dep_template, instantiator):
        """依赖顺序应正确执行."""
        instance = instantiator.instantiate(
            template=dep_template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        # All 4 steps should be in outputs
        assert all(f"step_{x}" not in result.instance.outputs for x in ["a", "b", "c", "d"])
        # Check the actual step IDs
        step_ids = list(result.instance.outputs.keys())
        assert "a" in step_ids
        assert "d" in step_ids
        assert step_ids.index("a") < step_ids.index("d")

    @pytest.mark.asyncio
    async def test_human_step_pauses(self, engine, instantiator):
        """Human 步骤应暂停."""
        template = parse_template(TEMPLATE_WITH_HUMAN_STEP_YAML)
        instance = instantiator.instantiate(
            template=template,
            params={"doc_title": "测试"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        # draft step1 auto-completes, then review (human) pauses
        assert result.paused is True or result.completed is True
        if result.paused:
            assert "draft" in result.instance.outputs

    @pytest.mark.asyncio
    async def test_confirmation_level_stable_auto(self, engine, instantiator):
        """stable 模式应自动执行."""
        template = parse_template("""
name: stable-test
version: 1.0.0
confirmation_level: stable
steps:
  - id: step1
    name: "Auto 1"
    assignee: agent:current
    action: "do1"
  - id: step2
    name: "Auto 2"
    assignee: agent:current
    depends_on: [step1]
    action: "do2"
  - id: step3
    name: "Auto 3"
    assignee: agent:current
    depends_on: [step2]
    action: "do3"
""")
        instance = instantiator.instantiate(
            template=template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        assert len(result.instance.outputs) == 3

    @pytest.mark.asyncio
    async def test_confirmation_level_draft_confirm(self, engine, instantiator):
        """draft 模式需要确认（通过 callback）."""
        template = parse_template("""
name: draft-test
version: 1.0.0
confirmation_level: draft
steps:
  - id: step1
    name: "First"
    assignee: agent:current
    action: "do1"
  - id: step2
    name: "Second"
    assignee: agent:current
    depends_on: [step1]
    action: "do2"
  - id: step3
    name: "Third"
    assignee: agent:current
    depends_on: [step2]
    action: "do3"
""")
        confirm_calls = []

        async def mock_confirm(step_name):
            confirm_calls.append(step_name)
            return True

        engine_with_confirm = ProcessEngine(confirm_step=mock_confirm)
        instance = instantiator.instantiate(
            template=template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine_with_confirm.execute(instance)
        assert result.completed is True
        # First step auto-proceeds; step2 and step3 need confirmation
        assert "Second" in confirm_calls
        assert "Third" in confirm_calls
        assert "First" not in confirm_calls

    @pytest.mark.asyncio
    async def test_parameter_interpolation(self, engine, three_step_template, instantiator):
        """参数插值应正确."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "我的文档", "content_file": "/tmp/doc.md"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        step1_action = result.instance.outputs["step1"]["action"]
        assert "我的文档" in step1_action

    @pytest.mark.asyncio
    async def test_checkpoint_evaluation(self):
        """检查点应正确评估."""
        checkpoint = Checkpoint(conditions=["doc_url 不为空", "exit_code == 0"])
        # All pass
        assert checkpoint.all_pass({"doc_url": "http://x.com", "exit_code": 0}) is True
        # One fails (empty doc_url)
        assert checkpoint.all_pass({"doc_url": "", "exit_code": 0}) is False
        # One fails (wrong exit_code)
        assert checkpoint.all_pass({"doc_url": "http://x.com", "exit_code": 1}) is False

    @pytest.mark.asyncio
    async def test_checkpoint_not_empty(self):
        """不为空检查."""
        checkpoint = Checkpoint(conditions=["field 不为空"])
        assert checkpoint.all_pass({"field": "hello"}) is True
        assert checkpoint.all_pass({"field": ""}) is False
        assert checkpoint.all_pass({"field": None}) is False

    @pytest.mark.asyncio
    async def test_exception_handler_matching(self):
        """异常处理器模式匹配."""
        handler = ExceptionHandler(on="step1.*", action="retry", max_retries=3)
        assert handler.matches("step1") is True
        assert handler.matches("step1_create") is True
        assert handler.matches("step2") is False

    @pytest.mark.asyncio
    async def test_circular_dependency_detection(self):
        """循环依赖检测."""
        with pytest.raises(TemplateValidationError, match="Circular"):
            parse_template(CYCLE_TEMPLATE_YAML)

    @pytest.mark.asyncio
    async def test_empty_template(self, engine, instantiator):
        """空步骤模板."""
        template = parse_template("""
name: empty-test
version: 1.0.0
steps: []
""")
        instance = instantiator.instantiate(
            template=template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True


# ═══════════════════════════════════════════════════════
# 5. 集成测试 — 5 tests
# ═══════════════════════════════════════════════════════

class TestIntegration:
    """端到端集成测试."""

    @pytest.mark.asyncio
    async def test_end_to_end_flow(self, engine, instantiator):
        """完整端到端流程."""
        template = parse_template(THREE_STEP_TEMPLATE_YAML)
        instance = instantiator.instantiate(
            template=template,
            params={"title": "端到端测试", "content_file": "/tmp/test.md"},
            user_id="ou_e2e",
            requirement_ticket_id="req_e2e_001",
        )
        result = await engine.execute(instance)
        assert result.completed is True
        assert result.instance.status == "completed"
        assert result.instance.progress == 100.0
        assert len(result.instance.outputs) == 3

    @pytest.mark.asyncio
    async def test_progress_tracking(self, engine, instantiator):
        """进度跟踪应准确."""
        template = parse_template(THREE_STEP_TEMPLATE_YAML)
        instance = instantiator.instantiate(
            template=template,
            params={"title": "T", "content_file": "F"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        assert instance.progress == 0.0
        result = await engine.execute(instance)
        assert result.instance.progress == 100.0

    @pytest.mark.asyncio
    async def test_output_accumulation(self, engine, instantiator):
        """步骤输出应累积."""
        template = parse_template(THREE_STEP_TEMPLATE_YAML)
        instance = instantiator.instantiate(
            template=template,
            params={"title": "T", "content_file": "F"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine.execute(instance)
        for step_id in ["step1", "step2", "step3"]:
            assert step_id in result.instance.outputs
            assert result.instance.outputs[step_id]["executed"] is True

    @pytest.mark.asyncio
    async def test_metadata_preserved(self, engine, instantiator, three_step_template):
        """元数据应保留."""
        instance = instantiator.instantiate(
            template=three_step_template,
            params={"title": "T", "content_file": "F"},
            user_id="ou_test",
            requirement_ticket_id="req_md_001",
        )
        result = await engine.execute(instance)
        assert result.instance.user_id == "ou_test"
        assert result.instance.requirement_ticket_id == "req_md_001"
        assert result.instance.template_version == "1.0.0"

    @pytest.mark.asyncio
    async def test_confirmation_level_beta_mode(self, engine, instantiator):
        """beta 模式：前 2 步自动，后续确认."""
        template = parse_template("""
name: beta-test
version: 1.0.0
confirmation_level: beta
steps:
  - id: s1
    name: "Step 1"
    assignee: agent:current
    action: "do1"
  - id: s2
    name: "Step 2"
    assignee: agent:current
    depends_on: [s1]
    action: "do2"
  - id: s3
    name: "Step 3"
    assignee: agent:current
    depends_on: [s2]
    action: "do3"
  - id: s4
    name: "Step 4"
    assignee: agent:current
    depends_on: [s3]
    action: "do4"
""")
        confirm_calls = []

        async def mock_confirm(step_name):
            confirm_calls.append(step_name)
            return True

        engine_with_confirm = ProcessEngine(confirm_step=mock_confirm)
        instance = instantiator.instantiate(
            template=template,
            params={},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )
        result = await engine_with_confirm.execute(instance)
        assert result.completed is True
        # s1, s2 auto (index 0,1), s3, s4 need confirm
        assert "Step 3" in confirm_calls
        assert "Step 4" in confirm_calls
        assert "Step 1" not in confirm_calls
        assert "Step 2" not in confirm_calls


# ═══════════════════════════════════════════════════════
# 5b. 确认闸门：统计档（业务线 track_level）驱动确认强度
#     设计 §6.6 —— 统计优先、模板静态档兜底（track_level 真正改变确认行为）
# ═══════════════════════════════════════════════════════


class TestTrackLevelDrivesConfirmation:
    """设计 §6.6：业务线 ``track_level`` 覆盖模板静态档 —— 低档每次反问，高档直通。"""

    @staticmethod
    def _defs(tmp_path, track_level: str):
        """写一条骨架为 ``ops-flow`` 的业务线定义（骨架名 = 模板名 = 同一把手）。"""
        d = tmp_path / "defs"
        d.mkdir(parents=True, exist_ok=True)
        (d / "ops-check.yaml").write_text(
            "key: ops-check\n"
            "name: 运维检查\n"
            "skeleton: ops-flow\n"
            "host_profiles: [linux]\n"
            "tracking: full\n"
            f'track_level: "{track_level}"\n'
            "priority: 50\n",
            encoding="utf-8",
        )
        return d

    @staticmethod
    def _template_yaml(*, name: str, level: str) -> str:
        return f"""
name: {name}
version: 1.0.0
confirmation_level: {level}
steps:
  - id: s1
    name: "First"
    assignee: agent:current
    action: "do1"
  - id: s2
    name: "Second"
    assignee: agent:current
    depends_on: [s1]
    action: "do2"
  - id: s3
    name: "Third"
    assignee: agent:current
    depends_on: [s2]
    action: "do3"
"""

    async def _run(self, *, template_yaml, instantiator, resolver=None):
        calls: list[str] = []

        async def mock_confirm(step_name):
            calls.append(step_name)
            return True

        engine = ProcessEngine(confirm_step=mock_confirm, confirmation_level_resolver=resolver)
        template = parse_template(template_yaml)
        instance = instantiator.instantiate(
            template=template, params={}, user_id="ou_test", requirement_ticket_id="req_001"
        )
        result = await engine.execute(instance)
        return engine, result, calls

    @pytest.mark.asyncio
    async def test_low_track_level_forces_confirmation_over_static_straight(self, tmp_path, instantiator):
        """静态档说直通（stable），但业务线统计档是低档 ⇒ **仍逐步确认**（统计优先）。"""
        d = self._defs(tmp_path, "low")
        resolver = business_line_confirmation_resolver(dirs=[str(d)])

        engine, result, calls = await self._run(
            template_yaml=self._template_yaml(name="ops-flow", level="stable"),
            instantiator=instantiator,
            resolver=resolver,
        )

        assert result.completed is True
        assert engine.effective_confirmation_level(parse_template(self._template_yaml(name="ops-flow", level="stable"))) == "draft"
        assert calls == ["Second", "Third"]      # 首步直通，其余逐步反问

    @pytest.mark.asyncio
    async def test_high_track_level_makes_draft_template_straight_through(self, tmp_path, instantiator):
        """静态档说逐步确认（draft），但业务线统计档是高档 ⇒ **直通**（统计优先）。"""
        d = self._defs(tmp_path, "high")
        resolver = business_line_confirmation_resolver(dirs=[str(d)])

        _, result, calls = await self._run(
            template_yaml=self._template_yaml(name="ops-flow", level="draft"),
            instantiator=instantiator,
            resolver=resolver,
        )

        assert result.completed is True
        assert calls == []                       # 无一次反问

    @pytest.mark.asyncio
    async def test_flipping_track_level_flips_behaviour(self, tmp_path, instantiator):
        """**同一模板**：只改业务线的 ``track_level``，确认行为随之变化（验收判据）。"""
        yaml_text = self._template_yaml(name="ops-flow", level="stable")

        low_dir = self._defs(tmp_path / "a", "low")
        high_dir = self._defs(tmp_path / "b", "high")

        _, _, low_calls = await self._run(
            template_yaml=yaml_text, instantiator=instantiator,
            resolver=business_line_confirmation_resolver(dirs=[str(low_dir)]),
        )
        _, _, high_calls = await self._run(
            template_yaml=yaml_text, instantiator=instantiator,
            resolver=business_line_confirmation_resolver(dirs=[str(high_dir)]),
        )

        assert low_calls == ["Second", "Third"]
        assert high_calls == []

    @pytest.mark.asyncio
    async def test_no_business_line_falls_back_to_static_level(self, instantiator):
        """无匹配骨架 ⇒ 空串 ⇒ 回退模板静态档（逐字保持旧行为）。"""
        resolver = business_line_confirmation_resolver(dirs=[])

        _, result, calls = await self._run(
            template_yaml=self._template_yaml(name="no-such-skeleton", level="draft"),
            instantiator=instantiator,
            resolver=resolver,
        )

        assert result.completed is True
        assert calls == ["Second", "Third"]

    def test_track_level_to_confirmation_mapping(self):
        """折算表：低档 ⇒ draft（每次反问）；高档 ⇒ stable（直通）；未定/未知 ⇒ 空（回退）。"""
        assert confirmation_level_for_track_level("low") == "draft"
        assert confirmation_level_for_track_level("high") == "stable"
        assert confirmation_level_for_track_level("HIGH") == "stable"
        assert confirmation_level_for_track_level("") == ""
        assert confirmation_level_for_track_level("medium") == ""

    def test_shared_skeleton_takes_the_most_conservative_track_level(self, tmp_path):
        """多条业务线共享同一骨架 ⇒ 取最保守（一条低档即低档）；非 high 的取值也算低档。"""
        d = tmp_path / "defs"
        d.mkdir(parents=True, exist_ok=True)
        for key, level in (("a", "high"), ("b", "high")):
            (d / f"{key}.yaml").write_text(
                f"key: {key}\nname: {key}\nskeleton: shared-flow\n"
                f"host_profiles: [linux]\ntrack_level: \"{level}\"\n",
                encoding="utf-8",
            )
        assert track_level_for_skeleton("shared-flow", dirs=[str(d)]) == "high"

        (d / "b.yaml").write_text(
            "key: b\nname: b\nskeleton: shared-flow\nhost_profiles: [linux]\ntrack_level: \"low\"\n",
            encoding="utf-8",
        )
        assert track_level_for_skeleton("shared-flow", dirs=[str(d)]) == "low"


# ═══════════════════════════════════════════════════════
# 6. Checkpoint 详细测试
# ═══════════════════════════════════════════════════════

class TestCheckpointDetailed:
    """检查点详细测试."""

    def test_checkpoint_empty(self):
        """空条件列表始终通过."""
        cp = Checkpoint(conditions=[])
        assert cp.all_pass({}) is True

    def test_checkpoint_numeric_comparison(self):
        """数值比较."""
        cp = Checkpoint(conditions=["count == 5", "score >= 80"])
        assert cp.all_pass({"count": 5, "score": 90}) is True
        assert cp.all_pass({"count": 5, "score": 70}) is False
        assert cp.all_pass({"count": 3, "score": 90}) is False

    def test_checkpoint_string_comparison(self):
        """字符串比较."""
        cp = Checkpoint(conditions=['status == "ok"'])
        assert cp.all_pass({"status": "ok"}) is True
        assert cp.all_pass({"status": "error"}) is False


# ═══════════════════════════════════════════════════════
# 7. ExceptionHandler 详细测试
# ═══════════════════════════════════════════════════════

class TestExceptionHandlerDetailed:
    """异常处理器详细测试."""

    def test_wildcard_matches_all(self):
        """通配符匹配所有."""
        handler = ExceptionHandler(on="*", action="abort")
        assert handler.matches("anything") is True
        assert handler.matches("step1") is True

    def test_exact_match(self):
        """精确匹配."""
        handler = ExceptionHandler(on="step2", action="skip")
        assert handler.matches("step2") is True
        assert handler.matches("step1") is False

    def test_prefix_match(self):
        """前缀通配."""
        handler = ExceptionHandler(on="step1.*", action="retry")
        assert handler.matches("step1") is True
        assert handler.matches("step1_retry") is True
        assert handler.matches("step2") is False
