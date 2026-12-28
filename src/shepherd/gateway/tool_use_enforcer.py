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

from shepherd.providers import (
    MODEL_FAMILY_DEEPSEEK_V41,
    MODEL_FAMILY_GPT6,
    detect_model_family,
)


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
- 每步的检查点（✅ 标记）必须在进入下一步之前验证通过；**未验证前检查点保持关闭**，
  不因为「看起来差不多」就勾上
- **不要降级**：不能说"write_signal 失败了，但我在回复中总结了内容，效果一样"
- **不要跳过**：不能说"Step 3 的检查和 Step 2 类似，我直接做 Step 3"

### 工具失败时 · Scoped Failure Handling

工具调用失败只阻断**依赖该结果**的步骤，不是整轮任务一律停摆：
- **如实报告原始错误**：引用工具返回的错误原文（关键一行即可），不改写、不声称成功；
  失败的那一步不得标记完成，也不得用文字总结冒充它的结果
- **只停依赖步骤**：需要该失败结果才能继续的后续步骤停下来，写明「因 X 失败，Y 未执行」；
  不依赖该结果、且已获授权的任务可以继续做完
- **允许安全诊断**：只读检查、查看日志、读回文件、状态查询都可以做，用来定位失败原因
- **有界重试**：同一失败原因最多修正参数后重试 **2 次**（只改路径 / 参数等输入，不重复原样调用）；
  仍失败则报告并停止依赖步骤，不要无限重试
- **写操作超时或结果未知**：先对账（读回目标、查询状态）确认是否已经生效；确认前不重试；
  对账后仍无法确认，就升级给用户说明「结果未知」并请其决定，不要猜
- **权限拒绝与人工审批是硬边界**：被拒绝的写操作不得绕过，也不得换一个等价工具或路径再试一次；
  审批门被拒就停在那一步并如实报告

### 违规后果 · Violation Consequences

如果你违反上述规则：
- 你的回复将在送达用户前被框架拦截
- 用户将看到「⚠️ 流程验证失败」的提示，而非你的原始回复
- 这会降低用户对你的信任。诚实报告失败比编造成功更有价值。

---
"""

# ── 自我审查块：仅非推理族追加 · Self-Audit Block (non-reasoning families) ──
# 推理模型（GPT-6.x / DeepSeek V4.1）不追加：思维链里的自查是重复消耗推理预算。
ENFORCEMENT_SELF_AUDIT = """
### 自我审查协议 · Self-Audit Protocol

在生成最终回复之前，执行以下自查（在思维链中完成）：

1. 我刚才**声称**做了什么？（列出你计划说的每一句关于操作结果的陈述）
2. 我实际**调用**了哪些工具？（对照工具调用记录）
3. 工具的**实际输出**是什么？（不是你以为的输出，是系统返回的真实结果）
4. 是否存在不一致？（如果 1 和 2/3 不匹配 → 修正回复后再输出）

---
"""

# ── OpenAI 模型专用层：旧 GPT/Codex · OpenAI-Specific Layer ──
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

# ── OpenAI GPT-6.x 专用层：done/decision/blocker · GPT-6.x Pack ──
ENFORCEMENT_OPENAI_GPT6 = """
## 🔒 GPT-6.x 执行纪律 · GPT-6.x Execution Discipline

### 完成定义 · Done Definition
- 「完成」= 任务要求的每一项都已执行，且每一项都有工具返回的真实结果作证。
- 汇报时说明：做了哪些步骤、各自的实际结果是什么。只给结论不算交差。
- 没有调用工具、没有看到工具返回的步骤，不得声称完成；失败或部分成功如实写出。

### 决策边界 · Decision Boundaries
- 可以自行判断的细节（命名、顺序、等价实现）直接决定并继续，不要为此提问。
- 以下情况才算 blocker：缺少只有用户能提供的输入或凭据；需求相互冲突且无法从上下文取舍；操作不可逆且超出任务描述的范围。
- 遇到 blocker：把阻塞点、已尝试的路径、需要用户提供什么写清楚，同时继续完成未被阻塞的部分。

### 部分完成 · Partial-Blocker Handling
- 只完成一部分时，明确分成三段：已完成的部分（附证据）、被什么阻塞、下一步需要什么。
- 不要用「已完成」概括部分完成的结果，也不要把阻塞藏在段落中间。

### 反幻觉底线 · Anti-Hallucination Floor
- 不虚构验证：不得编造未执行过的测试、命令输出、工具返回或文件内容。
- 引用工具结果时以返回内容为准；返回错误就报告错误原文。
- 指令冲突时按「用户指令 > 管理员规范（项目 / Profile / 实例 `AGENTS.md`）> 仓库规范（`repo` / `nested` `AGENTS.md`）> 技能」的顺序处理；技能与现状不符时指出并引用该技能。

---
"""

# ── DeepSeek V4.1 专用层：thinking 默认开启 · DeepSeek V4.1 Pack ──
ENFORCEMENT_DEEPSEEK_V41 = """
## 🔒 DeepSeek V4.1 执行纪律 · DeepSeek V4.1 Execution Discipline

V4.1 默认开启 thinking 且 effort 为 high：推理 token 是预算，花在解决问题上，不要花在复读规则上。

### 先想清楚再动手 · Think Before Acting
- 动手前列出要验证的假设与最小步骤，选最直接的路径执行。
- 不在脑内模拟工具结果：需要信息就调用工具。

### 工具调用前确认参数 · Confirm Arguments
- 调用前核对路径、ID、必填参数与取值范围；不确定就先读或查询。
- 无依赖的调用可以并行；有依赖的必须等前一个结果返回。

### 基于真实输出汇报 · Report From Real Output
- 工具返回后按返回内容汇报；失败如实报告错误信息。
- 没有调用工具、没有看到返回的步骤，不得声称完成；不虚构验证。

### 部分完成时 · Partial Completion
- 明确说明已完成部分（附证据）、被什么阻塞、下一步需要什么。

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

# ── 子族 prompt pack 选择 · Sub-family prompt pack selection ──
# family 字符串保持兼容（openai / deepseek / google / anthropic / qwen / unknown）；
# 子族只在 build_injection 内决定用哪个文案块，不改变 family 或 NEEDS_ENFORCEMENT。

PACK_OPENAI_GPT6 = "openai_gpt6"
PACK_DEEPSEEK_V41 = "deepseek_v41"

# 模型族判据的唯一真源在 providers/provider_dialect.py（与 reasoning_effort
# 映射共用同一份正则，避免两处漂移）。
_PACK_BY_FAMILY = {
    MODEL_FAMILY_GPT6: PACK_OPENAI_GPT6,
    MODEL_FAMILY_DEEPSEEK_V41: PACK_DEEPSEEK_V41,
}


def detect_prompt_pack(model_name: str) -> Optional[str]:
    """解析模型子族对应的 prompt pack（唯一真源 · single source of truth）。

    返回 ``PACK_OPENAI_GPT6`` / ``PACK_DEEPSEEK_V41`` 或 ``None``（走 family 默认文案）。
    按边界匹配而非裸子串：``gpt-60`` 不命中 GPT-6.x，``deepseek-v4.10`` 不命中 V4.1。
    """
    family = detect_model_family(model_name)
    return _PACK_BY_FAMILY.get(family) if family else None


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

        分层顺序：框架边界 → 通用层（base）→ 自我审查块（仅非推理族）→ 模型专用层。
        子族 pack 由 :func:`detect_prompt_pack` 决定（GPT-6.x / DeepSeek V4.1）；
        ``inject_base`` / ``inject_openai`` / ``inject_google`` 开关语义不变。
        """
        if not self.should_inject(model_name):
            return ""

        family = self._detect_family(model_name)
        pack = detect_prompt_pack(model_name)
        # 推理族（GPT-6.x / DeepSeek V4.1）不追加 Self-Audit 块
        reasoning_pack = (
            (family == "openai" and pack == PACK_OPENAI_GPT6)
            or (family == "deepseek" and pack == PACK_DEEPSEEK_V41)
        )
        parts = [FRAMEWORK_BOUNDARY]

        # 通用层 · Base layer
        if self.config.inject_base:
            parts.append(ENFORCEMENT_BASE)
            if not reasoning_pack:
                parts.append(ENFORCEMENT_SELF_AUDIT)

        # 模型专用层 · Model-specific layer
        if family == "openai" and self.config.inject_openai:
            if pack == PACK_OPENAI_GPT6:
                parts.append(ENFORCEMENT_OPENAI_GPT6)
            else:
                parts.append(ENFORCEMENT_OPENAI)
        elif family == "google" and self.config.inject_google:
            parts.append(ENFORCEMENT_GOOGLE)
        elif family == "deepseek" and pack == PACK_DEEPSEEK_V41:
            parts.append(ENFORCEMENT_DEEPSEEK_V41)

        return "\n".join(parts)

    def _detect_family(self, model_name: str) -> str:
        """根据模型名检测模型族"""
        name_lower = model_name.lower()
        for family, patterns in AUTO_DETECT_PATTERNS.items():
            if any(p in name_lower for p in patterns):
                return family
        return "unknown"
