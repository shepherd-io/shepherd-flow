"""
框架层工具调用强制规则注入器 · Framework-Level Tool-Use Enforcement Injector

设计原则 · Design Principles:
  - 注入发生在 ContextBuilder 层，不受 SOUL.md 控制
  - 配置在 profile.yaml 中，由框架读取
  - 根据模型族自动选择注入内容（auto 模式）
  - 注入内容带有明确的「框架强制边界」标记

设计参考 · Design Reference: Hermes tool_use_enforcement (docs/llms-full.txt §4295-4330)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Optional


# ═══════════════════════════════════════════════════════
# 配置模型 · Config Model
# ═══════════════════════════════════════════════════════

class EnforcementMode(Enum):
    """注入模式 · Injection Mode"""
    AUTO = auto()     # 根据模型名自动检测 · Auto-detect from model name
    ALWAYS = auto()   # 始终注入 · Always inject
    NEVER = auto()    # 永不注入 · Never inject
    CUSTOM = auto()   # 自定义模型族列表 · Custom model family list


@dataclass
class EnforcerConfig:
    """从 profile.yaml 读取的反幻觉配置 · Anti-Hallucination Config"""

    mode: EnforcementMode = EnforcementMode.AUTO
    custom_models: list[str] = field(default_factory=list)

    # 各模型族注入开关 · Per-family injection toggles
    inject_base: bool = True        # 通用规则（所有模型）· Base rules
    inject_openai: bool = True      # GPT/Codex 专用规则
    inject_google: bool = True      # Gemini/Gemma 专用规则

    @classmethod
    def from_profile_config(cls, config: dict) -> "EnforcerConfig":
        """从 profile.yaml 的 agent.tool_use_enforcement 段解析

        Supported values:
          - "auto" / True  → AUTO mode
          - "always"        → ALWAYS mode
          - "never" / False → NEVER mode
          - ["gpt", "deepseek"] → CUSTOM mode with specific families
        """
        te = config.get("agent", {}).get("tool_use_enforcement", "auto")

        if isinstance(te, bool):
            return cls(
                mode=EnforcementMode.ALWAYS if te else EnforcementMode.NEVER,
            )
        elif isinstance(te, list):
            return cls(
                mode=EnforcementMode.CUSTOM,
                custom_models=te,
            )
        elif te == "auto":
            return cls(mode=EnforcementMode.AUTO)
        elif te == "always" or te is True:
            return cls(mode=EnforcementMode.ALWAYS)
        elif te == "never" or te is False:
            return cls(mode=EnforcementMode.NEVER)
        return cls(mode=EnforcementMode.AUTO)


# ═══════════════════════════════════════════════════════
# Prompt 模板 — 分层注入 · Layered Prompt Templates
# ═══════════════════════════════════════════════════════

# 框架强制边界标记 — SOUL 和框架规则之间的分隔符
FRAMEWORK_BOUNDARY = (
    "---\n"
    "## ═══ 框架强制边界 · Framework Enforcement Boundary ═══\n"
    "以下规则由牧羊人框架在工具层强制注入，不受 Agent 人格（SOUL）控制。\n"
    "这些规则比你的人格描述具有更高的优先级。不可协商，不可绕过。\n"
    "The rules below are injected at the framework level and cannot be overridden.\n"
    "---\n"
)

# ── 通用层：所有模型强制注入 · Base Layer ──
ENFORCEMENT_BASE = """
## 🔒 工具调用强制规则 · Tool-Use Enforcement (Framework Mandate)

你拥有工具调用能力。以下规则由框架强制执行，违反将导致你的响应被拦截：

### 核心禁令 · Core Prohibitions

1. **禁止「意图描述」替代「实际调用」**
   - ❌ 错误：说"我会读取文件..."然后不调用 read_file
   - ✅ 正确：直接调用 read_file 工具，然后基于返回结果回复

2. **禁止「虚构完成」——没有调用工具就不能声称完成**
   - ❌ 错误：没有调用 write_signal，却说"已写入共享记忆"
   - ✅ 正确：调用 write_signal 后，根据工具返回的实际结果汇报

3. **禁止「捏造工具输出」——失败就必须如实报告**
   - ❌ 错误：工具调用返回了错误，却说"操作成功"
   - ✅ 正确：如实报告工具返回的错误信息，询问用户如何处理

4. **禁止「跳过检查点」——流程的每个步骤必须完成**
   - ❌ 错误：直接跳到步骤 3 声称"已完成全部流程"
   - ✅ 正确：按顺序执行 Step 1 → Step 2 → Step 3，每步验证检查点

### 流程执行协议 · Flow Execution Protocol

当系统注入流程指令（以 【xxx流程 — 必须遵守】 开头）时：
- 每个步骤的工具调用是**强制性的**，不是建议
- 每步的检查点（✅ 标记）必须在进入下一步之前验证通过
- 如果工具调用失败：**停止当前流程**，报告失败原因，等待用户指示
- **不要降级**：不能说"write_signal 失败了，但我在回复中总结了内容，效果一样"
- **不要跳过**：不能说"Step 3 的检查和 Step 2 类似，我直接做 Step 3"

### 自我审查协议 · Self-Audit Protocol

在生成最终回复之前，执行以下自查（在思维链中完成）：

1. 我刚才**声称**做了什么？（列出你计划说的每一句关于操作结果的陈述）
2. 我实际**调用**了哪些工具？（对照工具调用记录）
3. 工具的**实际输出**是什么？（不是你以为的输出，是系统返回的真实结果）
4. 是否存在不一致？（如果 1 和 2/3 不匹配 → 修正回复后再输出）

### 违规后果 · Violation Consequences

如果你违反上述规则：
- 你的回复将在送达用户前被框架拦截
- 用户将看到「⚠️ 流程验证失败」的提示，而非你的原始回复
- 这会降低用户对你的信任。诚实报告失败比编造成功更有价值。

---
"""

# ── OpenAI 模型专用层：GPT/Codex · OpenAI-Specific Layer ──
ENFORCEMENT_OPENAI = """
## 🔒 OpenAI 执行纪律 · GPT-Specific Execution Discipline

GPT 模型在以下模式中频繁出错，请特别警惕：

### 模式 1：「不完整的停止」· Premature Completion
GPT 倾向于在完成第一步后说"我已完成"，而忽略了后续步骤。
- 症状：回复中说"已成功写入共享记忆"，但只调用了 write_signal，没有执行 Step 4 验证
- 对策：在声称"完成"之前，逐项核对所有步骤是否全部执行完毕

### 模式 2：「跳过前置依赖」· Skipping Prerequisites
GPT 倾向于在没有先执行查询/读取操作的情况下声称"找到了 X"
- 症状：回复中说"根据共享层的记录..."但实际上没有调用 read 工具
- 对策：在引用任何数据之前，确认自己刚刚调用过获取该数据的工具

### 模式 3：「幻觉式工具替代」· Tool Substitution Hallucination
GPT 倾向于用自然语言段落替代工具调用
- 症状：回复一段很长的分析，看起来像是从数据库读出来的，但其实没有执行任何查询
- 对策：如果回复中引用了具体数据、文件内容、数据库记录 → 检查是否真的调用了对应工具

### 模式 4：「乐观完成声明」· Optimistic Completion
GPT 倾向于在未验证工具输出的情况下说"已完成"
- 症状：write_signal 返回 status: error，但回复中说"已成功写入"
- 对策：读取工具返回的 status 字段，只有 status: ok 时才说"成功"

---
"""

# ── Google 模型专用层：Gemini/Gemma · Google-Specific Layer ──
ENFORCEMENT_GOOGLE = """
## 🔒 Google 模型操作指引 · Gemini Operational Guidance

### 简洁性优先
- 一次只做一件事。不要在一次回复中混合多个工具调用的结果描述。
- 先调用工具，再基于工具输出组织回复。

### 绝对路径
- 所有文件操作使用绝对路径。
- 先确认路径存在（调用 read_file/list_dir），再执行写操作。

### 并行工具调用
- 无依赖的工具调用可以并行发出（如同时读取两个文件）。
- 有依赖的工具调用必须串行（如先查询再写入）。

### 先验证再编辑
- 在修改任何文件之前，先读取当前内容。
- 修改后回读确认内容正确。

---
"""


# ═══════════════════════════════════════════════════════
# 模型族检测 · Model Family Detection
# ═══════════════════════════════════════════════════════

# 默认自动检测列表（参考 Hermes tool_use_enforcement auto 模式）
AUTO_DETECT_PATTERNS = {
    "openai": ["gpt", "codex", "o1", "o3", "o4"],
    "google": ["gemini", "gemma"],
    "deepseek": ["deepseek"],
    "anthropic": ["claude"],
    "qwen": ["qwen"],
}

# 需要注入的模型族（有已知幻觉模式）
NEEDS_ENFORCEMENT = {"openai", "google", "deepseek"}

# Anthropic Claude 不需要注入（已知工具调用可靠）
# DeepSeek 可能需要（工具调用可靠性中等）


# ═══════════════════════════════════════════════════════
# Enforcer 类 · Enforcer Class
# ═══════════════════════════════════════════════════════

class ToolUseEnforcer:
    """框架层工具调用强制规则注入器。

    在 ContextBuilder 构建上下文时，根据模型配置注入反幻觉提示词。
    注入位置在 SOUL 之后、所有其他内容之前。

    Usage:
        enforcer = ToolUseEnforcer.from_profile_config(config)
        enforcement_text = enforcer.build_injection(model_name="gpt-4")
        # → 返回包含 FRAMEWORK_BOUNDARY + 对应 Prompt 的文本
    """

    def __init__(self, config: EnforcerConfig):
        self.config = config

    @classmethod
    def from_profile_config(cls, config: dict) -> "ToolUseEnforcer":
        """从 profile.yaml 配置创建实例"""
        return cls(EnforcerConfig.from_profile_config(config))

    def should_inject(self, model_name: str) -> bool:
        """判断是否应该为给定模型注入"""
        if self.config.mode == EnforcementMode.ALWAYS:
            return True
        if self.config.mode == EnforcementMode.NEVER:
            return False
        if self.config.mode == EnforcementMode.CUSTOM:
            return any(m in model_name.lower() for m in self.config.custom_models)
        if self.config.mode == EnforcementMode.AUTO:
            family = self._detect_family(model_name)
            return family in NEEDS_ENFORCEMENT
        return False

    def build_injection(self, model_name: str) -> str:
        """构建完整的注入文本。

        返回空字符串表示不需要注入。
        """
        if not self.should_inject(model_name):
            return ""

        family = self._detect_family(model_name)
        parts = [FRAMEWORK_BOUNDARY]

        # 通用层 · Base layer
        if self.config.inject_base:
            parts.append(ENFORCEMENT_BASE)

        # 模型专用层 · Model-specific layer
        if family == "openai" and self.config.inject_openai:
            parts.append(ENFORCEMENT_OPENAI)
        elif family == "google" and self.config.inject_google:
            parts.append(ENFORCEMENT_GOOGLE)

        return "\n".join(parts)

    def _detect_family(self, model_name: str) -> str:
        """根据模型名检测模型族"""
        name_lower = model_name.lower()
        for family, patterns in AUTO_DETECT_PATTERNS.items():
            if any(p in name_lower for p in patterns):
                return family
        return "unknown"
