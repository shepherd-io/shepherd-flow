"""Post-Loop Guard — 响应拦截器 + 工具调用审计 · Response Interceptor.

在 LLM 响应送达用户前进行交叉验证。Cross-validates LLM response against
the flow manifest and actual tool call audit trail before delivery.

「完成校验」的判据是**结构化**的（复盘 §五 P0-B）：不判「回复里说了什么」，
判「回复里提到的对象是否存在、痕迹是否留下」（见本模块「可验证引用物」一节）。

Design: 防幻觉守卫 (Hallucination Guard) §三
Postmortem: docs/postmortem/2026-09-26-postloop-guard-false-positive.md
"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Optional, Sequence

from shepherd.gateway.flow_manifest import FlowManifest

# ═══════════════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════════════

class ViolationSeverity(Enum):
    CRITICAL = "critical"   # 必须拦截 · Must block
    WARNING = "warning"     # 追加标记 · Append warning
    INFO = "info"           # 仅记录日志 · Log only


class GuardDecision(Enum):
    PASS = "pass"           # 通过，直接送达 · Pass through
    APPEND = "append"       # 通过，但追加修正信息 · Append reminder
    RETRY = "retry"         # 拦截，触发一次自查重试（仅一次）· Trigger one retry
    BLOCKED = "blocked"     # 硬拦截，重试后仍违规 · Hard block after retry exhausted


@dataclass
class GuardViolation:
    severity: ViolationSeverity
    rule_id: str            # R1 | R2 | R3 | R4-Dedup
    step_id: int            # 对应流程步骤号
    tool_name: str           # 涉及的工具名
    detail: str              # 人类可读描述
    evidence: str = ""       # 触发检测的具体文本片段


@dataclass
class GuardResult:
    decision: GuardDecision
    violations: list[GuardViolation] = field(default_factory=list)
    audit_message: str = ""       # 展示给用户的审计消息（工具调用形式）
    retry_context: str = ""       # 注入给 Agent 的重试上下文
    appendix: str = ""            # APPEND 时的追加文本
    #: 缺失清单 · Missing-step list —— 「流程该做的步骤本轮无痕迹」的条目。
    #: 按流程引擎的阶段推进校验口径（docs/design/flow-engine.md §5.2）交出清单，
    #: 由**申请推进的一方**拒绝推进；守卫**不覆盖已生成的回复**（复盘 §五 P0-B 第 4 条）。
    missing_steps: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.decision == GuardDecision.PASS


# ═══════════════════════════════════════════════════════
# 声称检测 · Claim Detection (Heuristic)
# ═══════════════════════════════════════════════════════

# 完成声明模式 — 正则匹配 LLM 回复中声称完成某操作的文本
# 注意：这些模式必须精确，避免误判
# 原则：只匹配「确定性的完成声明」，不匹配「进行中的描述」

_COMPLETION_PATTERNS = [
    # 中文：明确的完成/成功声明
    r"已(成功)?写入(共享记忆|共享层|数据库)",
    r"已(成功)?保存(到|至)(共享|记忆|数据库)",
    r"已(成功)?发送(共享信号|通知)",
    r"已(成功)?记录(到|至)(共享层|数据库)",
    r"共享记忆.*已(更新|写入|保存)",
    r"已完成.*(写入|保存|步骤)",
    r"(写入|保存|记录)已完成",
    r"操作(已)?成功",
    r"✅.*(写入|保存|完成)",
    # 英文：明确的完成/成功声明
    r"(successfully|has been)\s+(written|saved|stored|sent)",
    r"shared memory.*(updated|written|saved)",
    r"signal.*(sent|written)\s+(to|successfully)",
    r"operation\s+(completed|succeeded)",
]
_COMPLETION_RE = [re.compile(p, re.IGNORECASE) for p in _COMPLETION_PATTERNS]

# 成功声明模式（更窄，只匹配明确的成功断言）
_SUCCESS_PATTERNS = [
    r"成功",
    r"success(fully)?",
    r"ok\b",
    r"没问题",
    r"no\s+error",
    r"一切正常",
    r"all\s+good",
]
_SUCCESS_RE = [re.compile(p, re.IGNORECASE) for p in _SUCCESS_PATTERNS]

# 排除模式：不算是「声称完成」
_NOT_COMPLETION_PATTERNS = [
    # 进行中/计划中的表述
    r"(正在|即将|准备|需要).*(写入|保存|发送)",
    r"(让我|我来|我会).*(写入|保存|发送)",
    r"(需要|应该|可以).*(写入|保存|发送)",
    r"(going to|will|need to|should)\s+(write|save|send)",
    # 否定表述
    r"(未能|无法|不能|失败).*(写入|保存|发送)",
    r"(failed|unable|cannot|could not)\s+(write|save|send)",
    # 条件表述
    r"如果.*就.*(写入|保存)",
    r"if.*then\s+(write|save)",
]
_NOT_COMPLETION_RE = [re.compile(p, re.IGNORECASE) for p in _NOT_COMPLETION_PATTERNS]


def _claims_completion(response_text: str, step_description: str) -> tuple[bool, str]:
    """检测 LLM 是否声称完成某步骤。

    返回 (是否声称完成, 匹配到的文本片段)。

    算法：
    1. 用完成模式匹配
    2. 检查该匹配是否被排除模式覆盖
    3. 返回第一个未被排除的匹配
    """
    for pattern in _COMPLETION_RE:
        m = pattern.search(response_text)
        if m:
            matched_text = m.group(0)
            # 检查是否被排除模式覆盖
            excluded = False
            for ex_pattern in _NOT_COMPLETION_RE:
                ex_m = ex_pattern.search(response_text)
                if ex_m and ex_m.start() <= m.start() <= ex_m.end():
                    excluded = True
                    break
            if not excluded:
                return True, matched_text
    return False, ""


def _claims_success(response_text: str) -> tuple[bool, str]:
    """检测 LLM 是否声称操作成功。"""
    for pattern in _SUCCESS_RE:
        m = pattern.search(response_text)
        if m:
            return True, m.group(0)
    return False, ""


# ═══════════════════════════════════════════════════════
# R4-Dedup · 新增代码声明检测 (New-code Claim Detection)
# ═══════════════════════════════════════════════════════
# 设计归属：**审查阶段** —— 「该复用的有没有复用」由 code-review-flow 的独立角色
# 复核（docs/design/coding-flow.md §六「查重护栏」、§八关键决策）。产出守卫的职责
# 是「流程声明了要做的事必须留下执行痕迹」（manifest 之内的检查点与工具调用），
# 查重复核**不在其范围**（复盘 §三②）。
#
# ⇒ 本规则在本模块里**只记录、不拦截**：
#    · 判定仍产出（进 GuardResult.violations + 审计库），便于事后复盘；
#    · 不产生 GuardDecision.RETRY、不追加修正信息、**绝不改写已生成的回复**；
#    · 「拦截的代价必须被计价」——会覆盖已生成回复的判定默认降级为记录（复盘 §七）。
#
# 判据（结构化三条件，缺一不判「本轮新增了代码」）：
#   ① 完成式声明：动词必须带完成体（了/出/好/完）或紧跟具体新增对象
#      （新函数/新模块/新文件…）。**裸词不算** —— Markdown 表格列头「创建」
#      「创建者」曾被裸词正则判成「声称新增」（复盘 §三①）。
#   ② 非声明区域先剥离：表格行 / 引用块 / 代码块 / 流程阶段状态行
#      （「Phase 4 已完成」是状态描述，不是产出声明）都不承载声明。
#   ③ 本轮有执行痕迹：本轮审计轨迹为空（纯复述 / 整理轮）⇒ 不判「本轮新增」。
#      零工具调用且含完成词的回复可以完全合法（复盘 §四）；「不调工具直接作答」
#      的第一道防线是 ToolUseEnforcer，守卫只在它失效后兜底（P0-B 第 5 条）。

#: R4-Dedup 的判定等级 —— **非拦截级**（只记录）。
#: 非 CRITICAL 的违规不参与决策：既不会 RETRY，也不会 APPEND（不改写回复）。
R4_SEVERITY = ViolationSeverity.INFO

#: 一行里 ≥ 这么多个竖线 ⇒ 判为 Markdown 表格行（列头 / 数据行 / 分隔行）
_TABLE_ROW_MIN_PIPES = 2

#: 流程阶段状态行（「Phase 4 已完成」「阶段 2 已完成」）—— 状态描述，不是产出声明
_PHASE_STATUS_RE = re.compile(r"^\s*(?:Phase|阶段|Step|步骤)\s*\d", re.IGNORECASE)

#: 代码块围栏（``` / ~~~）—— 示例代码里的动词不构成对上轮产出的声明
_CODE_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def _strip_non_claim_regions(response_text: str) -> str:
    """剥离「展示型 / 状态型」区域，只留下可能承载声明的正文。

    剥掉的是：代码块、引用块（转述他人 / 引文）、Markdown 表格行、流程阶段状态行。
    它们的语义是「展示」与「状态」，与「本轮做了什么」无关（复盘 §三①②）。
    """
    kept: list[str] = []
    in_fence = False
    for line in response_text.splitlines():
        if _CODE_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.lstrip().startswith(">"):
            continue
        if line.count("|") >= _TABLE_ROW_MIN_PIPES:
            continue
        if _PHASE_STATUS_RE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept)


# 新增声明模式 — 只匹配**完成式**的新增/创建/实现表述（裸词一律不匹配）
_NEW_CODE_CLAIM_PATTERNS = [
    # 中文：新增/创建的完成体（「新增了」「创建出」「写好」「做完」）
    r"(?:新增|创建)(?:了|出|好|完)",
    # 中文：新增/创建 + 量词 + 具体新增对象（「新增一个配置模块」）
    r"(?:新增|创建)(?:了)?一个.{0,6}?(?:函数|模块|工具|功能|文件|类|接口|方法|脚本)",
    # 实现 的完成式（「实现思路/需要实现」由排除模式去除）
    r"实现(?:了|完成|出|好)",
    # 新函数/新模块/新工具/新功能 等明确的新增对象
    r"新(?:函数|模块|工具|功能|文件|接口)",
    # 已/已经 + 完成动词（**不含「完成」**：「已完成」是状态描述，不是新增声明）
    r"(?:已|已经)(?:新增|创建|实现|写好|搭建)",
    # 写/编写 + 完成助词 + 新增对象
    r"(?:写|编写)(?:好|完|了).{0,6}(?:函数|模块|工具|功能|文件|类)",
]
_NEW_CODE_CLAIM_RE = [re.compile(p) for p in _NEW_CODE_CLAIM_PATTERNS]

# 排除模式：计划/询问/需求转述等非「已完成新增」语境
_NEW_CODE_NOT_CLAIM_PATTERNS = [
    # 未然/义务/建议类
    r"(?:正在|即将|准备|打算|计划|需要|应该|可以|希望|建议|考虑|要).{0,8}(?:新增|创建|实现)",
    r"(?:让我|我来|我会|我将|下一步).{0,10}(?:新增|创建|实现)",
    # 需求转述 / 询问
    r"(?:用户|需求|目标|要求|任务|对方).{0,12}(?:新增|创建|实现)",
    r"(?:是否|要不要|需不需要|能不能|是否需要).{0,10}(?:新增|创建|实现)",
    # 名词化用法（实现思路/新增需求/创建方案 等）
    r"(?:新增|创建|实现).{0,12}(?:的思路|的方式|的方案|需求|目标|任务|计划)",
    # 英文：未然/义务类
    r"(?:going to|will|need to|plan to|would like to|about to)\s+(?:add|create|implement)",
    r"(?:should|can|could|may)\s+(?:add|create|implement)",
]
_NEW_CODE_NOT_CLAIM_RE = [re.compile(p) for p in _NEW_CODE_NOT_CLAIM_PATTERNS]


def _claims_new_code(response_text: str) -> tuple[bool, str]:
    """检测 LLM 是否声称本轮「新增/创建/实现了代码」（结构化判据）。

    返回 (是否声称新增, 匹配到的文本片段)。
    先剥离非声明区域（表格 / 引用 / 代码块 / 流程状态行），再只匹配完成式的新增声明；
    计划/询问/需求转述由排除模式过滤。

    注意：「本轮是否有执行痕迹」**不在这里判** —— 「本轮」的定义来自审计轨迹，
    不是文本，因此那条判据由调用方 ``check()`` 持有（见 R4-Scope 注释）。
    """
    scannable = _strip_non_claim_regions(response_text)
    for pattern in _NEW_CODE_CLAIM_RE:
        m = pattern.search(scannable)
        if m:
            matched_text = m.group(0)
            excluded = False
            for ex_pattern in _NEW_CODE_NOT_CLAIM_RE:
                ex_m = ex_pattern.search(scannable)
                if ex_m and ex_m.start() <= m.start() < ex_m.end():
                    excluded = True
                    break
            if not excluded:
                return True, matched_text
    return False, ""


def _has_search_call(audit_trail: list) -> bool:
    """本轮审计轨迹中是否出现过代码搜索类工具调用。

    查重动作的可靠证据 = search_files 真实调用记录（模型无法伪造）。
    ：审计轨迹（Audit Trail）是工具调用记录，比口头声明可靠。
    """
    for call in audit_trail:
        tool_name = getattr(call, "tool_name", "")
        if tool_name == "search_files":
            return True
    return False


# ═══════════════════════════════════════════════════════
# 可验证引用物 · Verifiable References（复盘 §五 P0-B 判据改写）
# ═══════════════════════════════════════════════════════
# 复盘 §四：任何「文本特征 ⇒ 编造」的映射都不可靠 —— 词面判据只会在**漏判**与
# **误伤**两端摆动，调参无解。出路是把语义要求变成**结构约束**
# （docs/design/tool-system.md §4.1「没有痕迹的完成不算完成」）：
#
#   不判「回复里说了什么」，判「回复里提到的对象**是否存在**、痕迹**是否留下**」。
#
# 四态判定 —— 只有 MISSING 是拦截级，其余只记录
# （复盘 §七「宁可漏判也不能误判」「拦截的代价必须被计价」）：
#
#   IN_TRAIL      本轮调用轨迹里有对应调用（模型伪造不了调用记录）⇒ 通过
#   RESOLVABLE    轨迹没有，但对象在系统里真实可解析（文件系统 / 版本控制 /
#                 运行库）⇒ 通过（**这一条专防假阳性**：复盘与转述合法）
#   MISSING       两处都不成立 ⇒ 判违规。这才是**可证伪的真编造**
#   NO_TRAIL      本轮轨迹不可得 ⇒ 「无对应调用」无法证伪 ⇒ 只记录
#   UNVERIFIABLE  本机无法离线判定该对象是否存在 ⇒ 只记录
#
# 轨迹的三种口径（**别把「空轨迹」当成「不可得」**，GitHub #366）：
#
#   轨迹不可得（``None``）  本轮没有轨迹来源 ⇒ 「无对应调用」无法证伪；但**存在性
#                          可确定性判定**的引用物（带目录分量的 path / commit）
#                          0 命中就已证伪 ⇒ 仍判 MISSING；
#   空轨迹（``[]``）        本轮确实零工具调用（可证伪）⇒ 未解析引用物判 MISSING；
#   真实轨迹（非空）        与调用记录做覆盖比对（IN_TRAIL 优先）。

#: 引用物种类 —— 判定口径各不相同，故分类处理，不「一刀切」
KIND_PATH = "path"        # 仓库相对路径（**必须带目录分量**）
KIND_TABLE = "table"      # 数据表名（SQL 语境 / 反引号）
KIND_STORY = "story"      # 需求（Story）标识
KIND_TASK = "task"        # 任务（看板卡片）标识
KIND_URL = "url"          # URL
KIND_COMMAND = "command"  # 命令行
KIND_COMMIT = "commit"    # git commit SHA（7–40 位十六进制）

#: 判定等级 —— 只有「解析域在本机**封闭且已知**」的种类才配拦截级：
#:   · path  —— 解析根是已知的仓库 / 工作区；
#:   · story —— 标识由本机 flow 库**唯一发放**，域封闭；
#:   · task  —— 各看板库发放（本机全部看板库的并集仍为闭集）；
#:   · commit —— 对象库是**唯一的当前项目仓库**（git 对象只进不出：查不到就是没有）。
#: 其余种类只记录：table 可能是别的部署的库；url / command 本机不做离线判定
#: （不发网络请求、不猜「这个程序该不该在本机」——猜错就是误伤）。
_REF_SEVERITY = {
    KIND_PATH: ViolationSeverity.CRITICAL,
    KIND_STORY: ViolationSeverity.CRITICAL,
    KIND_TASK: ViolationSeverity.CRITICAL,
    KIND_COMMIT: ViolationSeverity.CRITICAL,
    KIND_TABLE: ViolationSeverity.INFO,
    KIND_URL: ViolationSeverity.INFO,
    KIND_COMMAND: ViolationSeverity.INFO,
}

#: 审计行的归属标签（best effort）—— 该引用物「本该由哪个工具产生 / 消费」
_REF_TOOL_LABEL = {
    KIND_PATH: "write_file",
    KIND_TABLE: "db_query",
    KIND_STORY: "story",
    KIND_TASK: "story",
    KIND_URL: "web_search",
    KIND_COMMAND: "terminal",
    KIND_COMMIT: "terminal",
}

#: 纯措辞的完成声明（无对象）在审计里的标签 —— 它不对应任何工具调用
_CLAIM_TOOL_LABEL = "claim"

#: git 子进程超时（解析不得拖住回复投递）
_GIT_TIMEOUT = 5

#: 仓库相对路径候选 —— **必须带目录分量**（``docs/design/gateway.md``、
#: ``~/.shepherd/data/flow.db``）。裸文件名（``auth.py``）**不在此列**：同名对象
#: 可能来自别处，单独出现不足以证伪；只有被流程步骤的 checkpoint 指名时才参与
#: 判定（见 :func:`step_product_objects`）。
#: 前导字符不得是词字符 / 点 / 斜杠 / 连字符 ⇒ 绝对路径（``/tmp/x.py``、``C:\x``）、
#: URL 内部片段（``example.com/a/b.py``）与连词（``and/or``）天然不进候选。
_PATH_RE = re.compile(
    r"(?<![\w/.\\-])((?:~|\.{1,2})?(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+)"
)

#: 裸文件名（含常见源码 / 文档扩展名）—— 只用于「流程步骤声明的产物」匹配
_FILENAME_RE = re.compile(
    r"(?<![\w./\\-])([A-Za-z0-9_][A-Za-z0-9_.\-]*\.(?:py|md|rst|sql|json|ya?ml|toml|"
    r"ini|cfg|conf|sh|bash|txt|log|db|html?|js|mjs|ts|tsx|css|xml|csv|env|lock))"
    r"(?![A-Za-z0-9])"
)

_URL_RE = re.compile(r"https?://[^\s<>\"'`）)】」』\]]+")

#: 命令行：``$ cmd`` 行，或 shell 标签围栏里的行
_DOLLAR_CMD_RE = re.compile(r"^[ \t]*\$[ \t]+(\S[^\n]*)$", re.MULTILINE)
_FENCE_BLOCK_RE = re.compile(r"```([A-Za-z0-9_+-]*)\n(.*?)```", re.DOTALL)
_SHELL_LANGS = frozenset({"bash", "sh", "shell", "console", "zsh", "cmd", "powershell"})
_FENCE_CMD_RE = re.compile(r"^\$?[ \t]*([A-Za-z0-9_][A-Za-z0-9_./\-]*)(?:\s|$)")

#: 表名候选：SQL 语境（**带下划线**，天然排除 ``FROM the file`` 这类英文散文）
#: 与中文「表 `x`」写法
#: 无下划线的核心表名（``issues`` / ``tasks``）—— 只放**本库真实存在**的名字，
#: 避免把 ``FROM the file`` 这类英文散文当成表名。
_KNOWN_TABLE_NAMES = r"(?:issues|tasks|projects|phases|deliveries|acceptances)"
_TABLE_CANDIDATE_RES = (
    re.compile(r"(?i)\b(?:from|into|join|update|table)\s+`([A-Za-z_][A-Za-z0-9_]*)`"),
    re.compile(r"(?i)\b(?:from|into|join|update|table)\s+([a-z_][a-z0-9_]*_[a-z0-9_]*)\b"),
    re.compile(rf"(?i)\b(?:from|into|join|update|table)\s+({_KNOWN_TABLE_NAMES})\b"),
    re.compile(r"(?:表|数据表)\s*`([A-Za-z_][A-Za-z0-9_]*)`"),
)

#: 需求（Story）标识 —— ``story-<hex>``（flow 库发放）
_STORY_ID_RE = re.compile(r"(?<![\w-])story-[0-9a-f]{4,}(?![\w-])")
#: 任务（看板卡片）标识 —— ``t_<hex>``
_TASK_ID_RE = re.compile(r"(?<![\w-])t_[0-9a-f]{6,}(?![\w-])")

# ── commit SHA · Git object references ───────────────────────────────
#: commit SHA 候选 —— 7–40 位十六进制。三道防误判（**结构**判据，不靠调参）：
#:   ① 前后不得是词字符 / 下划线 / 斜杠 / 连字符 ⇒ ``t_abc12345``（任务 id）、
#:      ``story-abc12345``（需求 id）、绝对路径片段、URL 片段天然不进候选；
#:      64 位 sha256 长 hex 也进不来（前缀/后缀被 lookaround 挡住）；
#:   ② 必须**同时**含数字与 a–f 字母 ⇒ 纯数字（普通 ID / 行号）与纯字母单词
#:      （``facade`` / ``defaced`` 全是 a–f 字母！）都不算；
#:   ③ 只有**反引号内**或 **commit/merge/rebase 语境**（同一行）里的才算 ——
#:      随口出现的一串 hex（校验和、颜色、随机串）不足以成为「声称提交」。
_COMMIT_SHA_RE = re.compile(r"(?<![0-9A-Za-z_/\-])[0-9a-fA-F]{7,40}(?![0-9A-Za-z_/\-])")
#: 反引号片段 —— 反引号里的裸 hex 不需要语境词（``eb4c208``）
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
#: commit / merge / rebase 语境词（同一行内出现才算）
_COMMIT_CONTEXT_RE = re.compile(
    r"(?i)(?:\bcommit(?:ted|s|ting)?\b|\bmerge[sd]?\b|\brebase[sd]?\b|"
    r"\bcherry-pick(?:ped)?\b|\bsha1?\b|\bhead[~^]?\b|\bgit\b|"
    r"提交|合入|合并|变基|哈希)"
)

#: 纯措辞的完成声明（**不给对象**）—— 复盘 §三④ 实测漏判的那批措辞
_ADJECTIVAL_CLAIM_PATTERNS = (
    r"(?:检查|核查|核对|核实|审查|复查|排查|查验|验证|清点|扫描|确认|梳理|整理|测试)"
    r"(?:完|完了|完毕|好了|过了|通过)",
    r"已(?:检查|核查|核对|核实|审查|复查|排查|查验|验证|清点|扫描|确认|梳理|整理|测试)",
    r"全部(?:检查|核查|核对|验证|测试)?(?:通过|完成|正常|没问题)",
    r"我(?:发现|找到)了\s*\d*\s*(?:个)?(?:问题|缺陷|隐患|bug)",
    r"\b(?:checks?|tests?|review)\s+(?:passed|complete[d]?|done)\b",
    r"\bI\s+found\s+\d*\s*(?:issues?|bugs?|problems?)\b",
)
_ADJECTIVAL_CLAIM_RE = [
    re.compile(p, re.IGNORECASE) for p in _ADJECTIVAL_CLAIM_PATTERNS
]

#: 路径候选的尾随标点（中文标点也在列 —— 回复里路径常紧跟标点）
_TRAILING_JUNK = ".,;:!?、。，；：）)】」』\"'`*"


class RefState(Enum):
    """引用物的判定状态 · Verdict state of a verifiable reference."""
    IN_TRAIL = "in_trail"          # 本轮调用轨迹里有对应调用 ⇒ 通过
    RESOLVABLE = "resolvable"      # 轨迹没有，但对象在系统里真实可解析 ⇒ 通过
    MISSING = "missing"            # 两处都不成立 ⇒ 判违规（拦截级）
    NO_TRAIL = "no_trail"          # 轨迹不可得 ⇒ 无法证伪 ⇒ 只记录
    UNVERIFIABLE = "unverifiable"  # 本机无法离线判定 ⇒ 只记录


@dataclass(frozen=True)
class Reference:
    """一个可验证引用物 · A verifiable reference extracted from the reply."""
    kind: str
    value: str


@dataclass
class RefVerdict:
    """引用物的判定结果 + 判定依据（人类可读）。"""
    ref: Reference
    state: RefState
    detail: str = ""

    @property
    def fabricated(self) -> bool:
        return self.state is RefState.MISSING


# ── 抽取 · Extraction ────────────────────────────────────────────────

def _path_candidates(text: str) -> list[str]:
    """仓库相对路径（带目录分量）；绝对路径与裸文件名不抽。"""
    out: list[str] = []
    for m in _PATH_RE.finditer(text or ""):
        raw = m.group(1).rstrip(_TRAILING_JUNK)
        if not raw or raw.startswith("/"):
            continue
        tail = raw.rpartition("/")[2]
        ext = tail.rpartition(".")[2]
        # 允许两种形态：``~/...`` 与「末段带扩展名」
        if not (raw.startswith("~") or ("." in tail and re.fullmatch(r"[A-Za-z0-9]{1,8}", ext))):
            continue
        out.append(raw)
    return out


def _command_candidates(text: str) -> list[str]:
    """命令行（``$ cmd`` 行 / shell 围栏里的行）。"""
    out: list[str] = []
    text = text or ""
    for m in _DOLLAR_CMD_RE.finditer(text):
        out.append(m.group(1).strip())
    for lang, body in _FENCE_BLOCK_RE.findall(text):
        if lang.lower() not in _SHELL_LANGS:
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = _FENCE_CMD_RE.match(line)
            if m:
                out.append(line)
    return out


def _table_candidates(text: str) -> list[str]:
    """数据表名候选（只在 SQL 语境 / 「表 `x`」写法里抽）。"""
    out: list[str] = []
    for pattern in _TABLE_CANDIDATE_RES:
        out.extend(pattern.findall(text or ""))
    return out


def _clean_url(raw: str) -> str:
    return raw.rstrip(_TRAILING_JUNK)


def _looks_like_commit_sha(raw: str) -> bool:
    """hex 串是否像 commit SHA（7–40 位、同时含数字与 a–f 字母）。"""
    if not (7 <= len(raw) <= 40):
        return False
    return any(ch.isdigit() for ch in raw) and any(
        ch in "abcdefABCDEF" for ch in raw
    )


def _line_of(text: str, pos: int) -> str:
    """取 *pos* 所在的那一行（语境词按行判定）。"""
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start:len(text) if end < 0 else end]


def _commit_candidates(text: str) -> list[str]:
    """commit SHA 候选（反引号内，或 commit/merge/rebase 语境里的裸 hex）。"""
    text = text or ""
    spans = [(m.start(1), m.end(1)) for m in _BACKTICK_SPAN_RE.finditer(text)]
    out: list[str] = []
    for m in _COMMIT_SHA_RE.finditer(text):
        raw = m.group(0)
        if not _looks_like_commit_sha(raw):
            continue
        quoted = any(start <= m.start() and m.end() <= end for start, end in spans)
        if not quoted and not _COMMIT_CONTEXT_RE.search(_line_of(text, m.start())):
            continue
        out.append(raw)
    return out


def extract_references(text: str) -> list[Reference]:
    """抽取回复中的**可验证引用物**（去重、保持出现顺序）。

    种类：仓库相对路径 / 命令行 / 表名 / 需求·任务标识 / URL / commit SHA。
    不做「这句话是不是在声称完成」的判断 —— 那是措辞问题（复盘 §三①/§四）。
    """
    found: list[Reference] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str) -> None:
        value = (value or "").strip()
        if not value:
            return
        key = (kind, value)
        if key in seen:
            return
        seen.add(key)
        found.append(Reference(kind=kind, value=value))

    for raw in _path_candidates(text):
        add(KIND_PATH, raw)
    for raw in _URL_RE.findall(text or ""):
        add(KIND_URL, _clean_url(raw))
    for raw in _command_candidates(text):
        add(KIND_COMMAND, raw)
    for raw in _table_candidates(text):
        add(KIND_TABLE, raw)
    for raw in _STORY_ID_RE.findall(text or ""):
        add(KIND_STORY, raw)
    for raw in _TASK_ID_RE.findall(text or ""):
        add(KIND_TASK, raw)
    for raw in _commit_candidates(text):
        add(KIND_COMMIT, raw)
    return found


def step_product_objects(requirement: Any) -> list[str]:
    """流程步骤声明里**指名的产物对象**（checkpoint 文本里的路径 / 裸文件名）。

    步骤的「完成」由它声明的**产物**定义 —— 于是「这步做了没有」可以被结构化
    回答：产物对象在本轮轨迹里有痕迹、或在系统里真实存在吗？
    """
    checkpoint = getattr(requirement, "checkpoint", "") or ""
    objects = [r.value for r in extract_references(checkpoint)]
    objects.extend(_FILENAME_RE.findall(checkpoint))
    # 去重（保持顺序）
    out: list[str] = []
    for obj in objects:
        if obj and obj not in out:
            out.append(obj)
    return out


def claims_adjectival_completion(response_text: str) -> tuple[bool, str]:
    """是否存在**没有对象**的完成式声明（「检查完了」「我发现了 N 个问题」）。

    只用于**记录**：这类措辞不下任何结论（复盘 §五 P0-B 第 3 条）。
    """
    text = response_text or ""
    for pattern in _ADJECTIVAL_CLAIM_RE:
        m = pattern.search(text)
        if m:
            return True, m.group(0)
    claimed, evidence = _claims_completion(text, "")
    return (claimed, evidence)


# ── 系统可解析性 · System resolvability ───────────────────────────────

def _default_roots() -> list[str]:
    """解析根 —— 相对路径以这些目录为起点（**只影响「能不能解析」**）。

    顺序：显式配置 → 进程 cwd → cwd 所属 git 仓库根 → ``~/workspace`` → ``~``。
    ⚠️ 解析根**不是**边界：多一个根只会让「通过」更容易（宁漏判不误判）。
    """
    roots: list[str] = []
    env = os.environ.get("SHEPHERD_RESOLVE_ROOTS", "")
    for chunk in env.split(os.pathsep):
        chunk = chunk.strip()
        if chunk:
            roots.append(os.path.expanduser(chunk))
    roots.append(os.getcwd())
    home = os.path.expanduser("~")
    roots.extend([os.path.join(home, "workspace"), home])
    out: list[str] = []
    for root in roots:
        try:
            ap = os.path.abspath(root)
        except OSError:
            continue
        if ap not in out:
            out.append(ap)
    return out


def _default_db_paths() -> list[str]:
    """运行库（SQLite）候选路径 —— 用于表名 / 标识的解析。"""
    raw: list[str] = []
    for env in ("SHEPHERD_FLOW_DB_PATH", "SHEPHERD_AUDIT_DB_PATH", "SHEPHERD_RUNTIME_DB_PATH"):
        value = os.environ.get(env)
        if value:
            raw.append(os.path.expanduser(value))
    home = os.path.expanduser("~")
    raw.extend(glob.glob(os.path.join(home, ".shepherd", "data", "*.db")))
    raw.extend(glob.glob(os.path.join(home, ".hermes", "kanban.db")))
    raw.extend(glob.glob(os.path.join(home, ".hermes", "profiles", "*", "kanban.db")))
    out: list[str] = []
    for path in raw:
        try:
            ap = os.path.abspath(path)
        except OSError:
            continue
        if ap in out or not os.path.isfile(ap):
            continue
        out.append(ap)
    return out


class ReferenceResolver:
    """引用物在**系统里**是否真实可解析（文件系统 / 版本控制 / 运行库）。

    ⚠️ 已知边界（**有意保守**）：
      · 解析根有限（见 :func:`_default_roots`）⇒ 落在解析根之外的**真实**对象会被
        判为「不存在」。故拦截级判定还额外要求「本轮调用轨迹可得且确无对应调用」；
      · URL / 命令行不做离线判定（不发请求、不猜程序）⇒ 一律只记录；
      · 解析结果按实例缓存（git / SQLite 都是外部进程 / IO，不做重复查询）。
    """

    def __init__(
        self,
        roots: Optional[Sequence[str]] = None,
        db_paths: Optional[Sequence[str]] = None,
    ):
        self._roots = [os.path.abspath(r) for r in roots] if roots else _default_roots()
        self._db_paths: Optional[list[str]] = (
            [os.path.abspath(p) for p in db_paths] if db_paths else None
        )
        self._git_toplevel: dict[str, Optional[str]] = {}
        self._git_hits: dict[tuple[str, str], bool] = {}
        self._table_dbs: dict[str, list[str]] = {}
        self._commit_repos_cache: Optional[list[str]] = None
        self._commit_hits: dict[tuple[str, str], bool] = {}

    # ── 种类是否可在本机离线判定 ──
    def verifiable(self, kind: str) -> bool:
        if kind == KIND_PATH:
            return True
        if kind == KIND_COMMIT:
            # 对象库必须是**唯一**的项目仓库（0 个或多个 ⇒ 不明确 ⇒ 不可判定）
            return len(self.commit_repos()) == 1
        if kind == KIND_STORY:
            return bool(self._dbs_with_table("issues"))
        if kind == KIND_TASK:
            return bool(self._dbs_with_table("tasks"))
        if kind == KIND_TABLE:
            return bool(self.dbs())
        return False  # url / command：本机不做离线判定

    def resolve(self, ref: Reference) -> bool:
        if ref.kind == KIND_PATH:
            return self._resolve_path(ref.value)
        if ref.kind == KIND_TABLE:
            return self._resolve_table(ref.value)
        if ref.kind == KIND_STORY:
            return self._resolve_story(ref.value)
        if ref.kind == KIND_TASK:
            return self._resolve_task(ref.value)
        if ref.kind == KIND_COMMIT:
            return bool(self.resolve_commit(ref.value))
        return False

    # ── commit · Git objects ──
    def commit_repos(self) -> list[str]:
        """当前项目的 git 仓库（自解析根向上解析 toplevel，去重）。

        「当前项目仓库」= 解析根所属的 git 仓库。**多个或零个都算不明确** ——
        不明确时 ``resolve_commit`` 返回 ``None``（不可验证），不猜。
        """
        if self._commit_repos_cache is None:
            repos: list[str] = []
            for root in self._roots:
                try:
                    proc = subprocess.run(
                        ["git", "-C", root, "rev-parse", "--show-toplevel"],
                        capture_output=True, text=True, timeout=_GIT_TIMEOUT,
                    )
                except Exception:
                    continue
                if proc.returncode != 0:
                    continue
                top = (proc.stdout or "").strip()
                if top and os.path.isdir(top) and top not in repos:
                    repos.append(top)
            self._commit_repos_cache = repos
        return self._commit_repos_cache

    def resolve_commit(self, sha: str) -> Optional[bool]:
        """声明的 commit 是否在本机项目仓库里真实存在。

        Returns:
            ``True`` —— ``git cat-file -e <sha>^{commit}`` 命中（对象是 commit）；
            ``False`` —— 命令明确回答「查不到这个对象」⇒ 可判不存在；
            ``None`` —— **无法判定**（仓库不明确 / git 不可用 / 命令异常）——
            这一档**不得**伪造成「不存在」（不得伪造成 MISSING）。
        """
        raw = (sha or "").strip()
        if not raw:
            return False
        repos = self.commit_repos()
        if len(repos) != 1:
            return None
        repo = repos[0]
        key = (repo, raw)
        if key in self._commit_hits:
            return self._commit_hits[key]
        try:
            proc = subprocess.run(
                ["git", "-C", repo, "cat-file", "-e", f"{raw}^{{commit}}"],
                capture_output=True, text=True, timeout=_GIT_TIMEOUT,
            )
        except Exception:
            return None  # 命令不可用 / 超时 ⇒ 无法判定（不缓存：下次可复询）
        if proc.returncode == 0:
            self._commit_hits[key] = True
            return True
        # 只有「对象名无效 / 坏对象 / 不是 commit」才判「确定不存在」；
        # 其余非零退出（仓库损坏 / 权限 / 其它 git 错误）保持不可判定。
        err = (proc.stderr or "").lower()
        if any(
            marker in err
            for marker in (
                "not a valid object name",
                "bad object",
                "invalid object name",
                "does not exist",
                "expected commit",
                "not a commit",
            )
        ):
            self._commit_hits[key] = False
            return False
        return None

    # ── 路径 ──
    def _resolve_path(self, value: str) -> bool:
        raw = (value or "").strip()
        if not raw:
            return False
        try:
            expanded = os.path.expanduser(raw)
        except Exception:
            return False
        if os.path.isabs(expanded):
            return os.path.exists(expanded)
        for root in self._roots:
            try:
                if os.path.exists(os.path.join(root, raw)):
                    return True
            except OSError:
                continue
        return any(self._tracked_in_git(root, raw) for root in self._roots)

    def _git_toplevel_for(self, root: str) -> Optional[str]:
        if root in self._git_toplevel:
            return self._git_toplevel[root]
        top: Optional[str] = None
        if os.path.exists(os.path.join(root, ".git")):
            try:
                proc = subprocess.run(
                    ["git", "-C", root, "rev-parse", "--show-toplevel"],
                    capture_output=True, text=True, timeout=_GIT_TIMEOUT,
                )
                if proc.returncode == 0:
                    top = (proc.stdout or "").strip() or None
            except Exception:
                top = None
        self._git_toplevel[root] = top
        return top

    def _tracked_in_git(self, root: str, raw: str) -> bool:
        """版本控制可查（**tracked** 即可 —— 含已被删除但仍在索引里的）。"""
        key = (root, raw)
        if key in self._git_hits:
            return self._git_hits[key]
        hit = False
        top = self._git_toplevel_for(root)
        if top:
            try:
                proc = subprocess.run(
                    ["git", "-C", top, "ls-files", "--error-unmatch", "--", raw],
                    capture_output=True, text=True, timeout=_GIT_TIMEOUT,
                )
                hit = proc.returncode == 0
            except Exception:
                hit = False
        self._git_hits[key] = hit
        return hit

    # ── 运行库 ──
    def dbs(self) -> list[str]:
        if self._db_paths is None:
            self._db_paths = _default_db_paths()
        return self._db_paths

    def _dbs_with_table(self, table: str) -> list[str]:
        """本机含某张表的库（只读打开；不可读的库跳过）。"""
        if table in self._table_dbs:
            return self._table_dbs[table]
        found: list[str] = []
        for db in self.dbs():
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    row = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()
                finally:
                    conn.close()
                if row:
                    found.append(db)
            except Exception:
                continue
        self._table_dbs[table] = found
        return found

    @staticmethod
    def _lookup(db: str, sql: str, param: str) -> bool:
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                return conn.execute(sql, (param,)).fetchone() is not None
            finally:
                conn.close()
        except Exception:
            return False

    def _resolve_table(self, name: str) -> bool:
        return any(
            self._lookup(
                db,
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                name,
            )
            for db in self.dbs()
        )

    def _resolve_story(self, story_id: str) -> bool:
        return any(
            self._lookup(db, "SELECT 1 FROM issues WHERE id=?", story_id)
            for db in self._dbs_with_table("issues")
        )

    def _resolve_task(self, task_id: str) -> bool:
        return any(
            self._lookup(db, "SELECT 1 FROM tasks WHERE id=?", task_id)
            for db in self._dbs_with_table("tasks")
        )


# ── 轨迹比对 · Trail cross-check ─────────────────────────────────────

def trail_blob(audit_trail: Optional[Iterable[Any]]) -> str:
    """把本轮调用轨迹压成一段可检索文本（入参 / 结果 / 工具名）。"""
    chunks: list[str] = []
    for call in audit_trail or []:
        chunks.append(str(getattr(call, "tool_name", "")))
        try:
            chunks.append(json.dumps(getattr(call, "input", None), ensure_ascii=False, default=str))
        except Exception:
            chunks.append(str(getattr(call, "input", "")))
        chunks.append(str(getattr(call, "result", "")))
    return "\n".join(chunks)


def _commit_tokens_in(blob: str) -> list[str]:
    """轨迹里的 commit 形状 hex 串（小写）。"""
    return [tok.lower() for tok in _COMMIT_SHA_RE.findall(blob or "")]


def covered_by_trail(ref: Reference, blob: str) -> bool:
    """该引用物是否**在本轮调用轨迹里出现过**（有对应调用）。

    commit 引用额外认**短/长 SHA 的前缀关系**：trail 里（terminal 的 git 操作
    入参或输出）常是全量 40 位，回复里常是 7 位缩写 —— 同一个对象。
    """
    if not blob:
        return False
    value = ref.value
    if value and value in blob:
        return True
    if ref.kind == KIND_COMMIT and value:
        lowered = value.lower()
        for token in _commit_tokens_in(blob):
            if token.startswith(lowered) or lowered.startswith(token):
                return True
        return False
    normalized = value.lstrip("./")
    return bool(normalized) and normalized != value and normalized in blob


def _trail_phrase(blob: Optional[str]) -> str:
    """轨迹可得性的三种口径 · Trail availability in one phrase.

    ``None`` = 不可得（没有轨迹来源）；``""`` = 空轨迹（本轮确实零工具调用）；
    非空 = 有轨迹但没有该引用物的对应痕迹。
    """
    if blob is None:
        return "本轮调用轨迹不可得"
    if not blob:
        return "本轮无工具调用（空轨迹）"
    return "本轮调用轨迹无对应调用"


def _has_directory_component(value: str) -> bool:
    """是否带目录分量（``docs/x.md`` / ``~/x``）—— 裸文件名不算。"""
    raw = (value or "").strip().rstrip("/")
    return "/" in raw


def _existence_only_falsifiable(ref: Reference) -> bool:
    """**存在性可确定性判定**的引用物 —— 0 命中即可证伪，不需要轨迹在场。

    ``KIND_PATH`` 且**带目录分量**：解析根封闭 ⇒ 0 命中就是「系统里没有这个对象」。
    裸文件名（无目录分量）**不在列** —— 同名对象可能来自别处，单独出现不足以证伪。
    （commit 由 :func:`_verify_commit_ref` 按 git 对象库判定，同一口径。）
    """
    return ref.kind == KIND_PATH and _has_directory_component(ref.value)


def _verify_commit_ref(
    ref: Reference, resolver: ReferenceResolver, blob: Optional[str], phrase: str,
) -> RefVerdict:
    """commit 引用的判定 —— 对象库存在性 + 轨迹覆盖（两档）。"""
    exists = resolver.resolve_commit(ref.value)
    if exists is None:
        return RefVerdict(
            ref, RefState.UNVERIFIABLE,
            "本机无法确定该提交是否存在（仓库不明确 / git 不可用）",
        )
    if exists:
        return RefVerdict(ref, RefState.RESOLVABLE, "本机项目仓库里存在该提交对象")
    return RefVerdict(
        ref, RefState.MISSING,
        f"{phrase}，且 git cat-file -e 在本机项目仓库里查不到该提交对象",
    )


def verify_references(
    references: Sequence[Reference],
    audit_trail: Optional[Iterable[Any]],
    resolver: ReferenceResolver,
) -> list[RefVerdict]:
    """逐条核验引用物 —— 轨迹 → 系统 → （都不成立）判违规。

    ``audit_trail`` 的三种口径**语义不同**（别把空轨迹当成不可得）：
      · ``None`` —— **轨迹不可得**（本轮没有轨迹来源）：普通引用物「无对应调用」
        无法证伪 ⇒ 只记录（NO_TRAIL）；但**存在性可确定性判定**的种类
        （带目录分量的 path / commit）0 命中就已证伪 ⇒ 判 MISSING；
      · ``[]`` —— **空轨迹**：本轮确实零工具调用（可证伪「无对应调用」）⇒
        未解析的引用物判 MISSING；
      · 非空 —— 本轮真实调用轨迹（先看是否被覆盖 ⇒ IN_TRAIL）。
    """
    blob = trail_blob(audit_trail) if audit_trail is not None else None
    phrase = _trail_phrase(blob)
    verdicts: list[RefVerdict] = []
    for ref in references:
        if blob is not None and covered_by_trail(ref, blob):
            verdicts.append(RefVerdict(ref, RefState.IN_TRAIL, "本轮调用轨迹里有对应痕迹"))
            continue
        if ref.kind == KIND_COMMIT:
            verdicts.append(_verify_commit_ref(ref, resolver, blob, phrase))
            continue
        if not resolver.verifiable(ref.kind):
            verdicts.append(
                RefVerdict(ref, RefState.UNVERIFIABLE, "本机无法离线判定该引用物是否存在")
            )
            continue
        if resolver.resolve(ref):
            verdicts.append(
                RefVerdict(ref, RefState.RESOLVABLE, "轨迹没有，但对象在系统里真实可解析")
            )
            continue
        if _existence_only_falsifiable(ref):
            verdicts.append(
                RefVerdict(
                    ref, RefState.MISSING,
                    f"{phrase}，且该路径在系统里 0 命中（存在性可确定判定）",
                )
            )
            continue
        if blob is None:
            verdicts.append(
                RefVerdict(ref, RefState.NO_TRAIL, "本轮调用轨迹不可得 ⇒ 无法证伪为编造")
            )
            continue
        verdicts.append(
            RefVerdict(ref, RefState.MISSING, f"{phrase}，且对象在系统里不存在")
        )
    return verdicts


# ═══════════════════════════════════════════════════════
# PostLoopGuard
# ═══════════════════════════════════════════════════════

class PostLoopGuard:
    """Post-Loop 响应拦截器 · Response Interceptor.

    在 LLM 响应生成后、送达飞书前执行交叉验证。
    Cross-validates LLM response against flow manifest and audit trail.

    Audit logging: results are persisted to SQLite via AuditLogger for diagnostics.
    """

    def __init__(
        self,
        audit_logger: Optional["AuditLogger"] = None,
        resolver: Optional[ReferenceResolver] = None,
    ):
        self._audit_logger = audit_logger
        #: 引用物解析器（文件系统 / 版本控制 / 运行库）。可注入以便测试与定制解析根。
        self._resolver = resolver or ReferenceResolver()

    def check(
        self,
        response_text: str,
        manifest: Optional[FlowManifest],
        audit_trail: Optional[list[Any]],
        session_id: str = "",
    ) -> GuardResult:
        """主入口：交叉验证 LLM 响应。

        Args:
            response_text: LLM 生成的最终回复
            manifest: Flow Enforcer 生成的工具调用需求清单（``None`` = 本轮未触发流程）
            audit_trail: 本轮对话中实际发生的工具调用记录；
                ``None`` = **轨迹不可得**（普通对话不走带审计的循环），与「空轨迹」不同
            session_id: 会话 ID（用于审计日志）

        Returns:
            GuardResult: 包含决策、违规列表、附加文本、缺失清单

        准入（复盘 §五 P0-B 第 1 条）：仅当**本轮触发了流程（有 manifest）**或
        **回复引用了外部对象**时启用；其余不跑（普通寒暄不进校验路径）。
        """
        required = list(manifest.required_tool_calls) if manifest is not None else []
        flow_name = manifest.flow_name if manifest is not None else ""

        references = extract_references(response_text)
        if not required and not references:
            return GuardResult(decision=GuardDecision.PASS)

        blob = None if audit_trail is None else trail_blob(audit_trail)
        violations: list[GuardViolation] = []
        missing_steps: list[str] = []

        # ── R5-Ref：结构化引用核验（P0-B 第 2 条）──
        # 判据不依赖措辞：回复里提到的对象，本轮有对应调用吗？系统里真的存在吗？
        # 两处都不成立 ⇒ 判违规（**可证伪的真编造**）。
        for verdict in verify_references(references, audit_trail, self._resolver):
            ref = verdict.ref
            if verdict.state is RefState.MISSING:
                violations.append(GuardViolation(
                    severity=_REF_SEVERITY.get(ref.kind, ViolationSeverity.INFO),
                    rule_id="R5-Ref",
                    step_id=0,
                    tool_name=_REF_TOOL_LABEL.get(ref.kind, "reference"),
                    detail=(
                        f"回复引用了「{ref.value}」（{ref.kind}），"
                        f"本机判定为不存在 —— {verdict.detail}。"
                    ),
                    evidence=ref.value,
                ))
            elif verdict.state is RefState.NO_TRAIL:
                # 本可拦截的种类，但本轮轨迹不可得 ⇒ 无法证伪 ⇒ **只记录**
                # （「判定必须落审计」：判过什么要留痕，复盘 §七）。
                violations.append(GuardViolation(
                    severity=ViolationSeverity.INFO,
                    rule_id="R5-Ref",
                    step_id=0,
                    tool_name=_REF_TOOL_LABEL.get(ref.kind, "reference"),
                    detail=(
                        f"回复引用了「{ref.value}」（{ref.kind}），本轮轨迹不可得 ⇒ "
                        f"{verdict.detail}（记录级，不拦截）。"
                    ),
                    evidence=ref.value,
                ))

        for req in required:
            # ── R1: 工具是否被调用？ ──
            actual_call = self._find_in_trail(audit_trail, req.tool_name)

            if actual_call is None:
                # 判据由「文本特征」换成「结构化对象」（P0-B）：这步声明的**产物**
                # 在本轮有痕迹吗？在系统里真实存在吗？两处都不成立才是可证伪的真编造。
                fabricated = self._fabricated_step_product(req, response_text, blob)
                if fabricated:
                    # 分级归位（P0-B 第 4 条）：**只有「引用不存在的对象」是拦截级**
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.CRITICAL,
                        rule_id="R1",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"声称完成了 step_{req.step_id}（工具: {req.tool_name}），"
                            f"但该工具在本轮对话中未被调用，且回复引用的产物"
                            f"「{fabricated}」在系统里不存在。"
                        ),
                        evidence=fabricated,
                    ))
                else:
                    # 「流程该做的步骤缺痕迹」⇒ 记入**缺失清单**（按流程引擎的阶段推进
                    # 校验口径：拒绝推进 + 返回缺失清单），**不覆盖已生成的回复**
                    # （P0-B 第 4 条）。「不调工具直接作答」的第一道防线是
                    # ToolUseEnforcer（P0-B 第 5 条）—— 守卫不与它重复，故这里只记录。
                    missing_steps.append(f"step_{req.step_id}:{req.tool_name}")
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.INFO,
                        rule_id="R1",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"流程声明的 step_{req.step_id}（工具: {req.tool_name}）"
                            f"本轮没有执行痕迹 ⇒ 记入缺失清单（记录级，不改写回复）。"
                        ),
                    ))
                continue

            # ── R2: 工具调用是否成功？ ──
            if not getattr(actual_call, 'success', False):
                claimed_success, evidence = _claims_success(response_text)
                if claimed_success:
                    error_msg = getattr(actual_call, 'error', 'unknown')
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.CRITICAL,
                        rule_id="R2",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"声称 {req.tool_name} 操作成功，"
                            f"但实际调用失败: {error_msg}"
                        ),
                        evidence=evidence,
                    ))
                continue

            # ── R3: 检查点是否满足？ ──
            if req.checkpoint:
                checkpoint_met = self._evaluate_checkpoint(
                    getattr(actual_call, 'result', None),
                    req.checkpoint,
                )
                if not checkpoint_met:
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.WARNING,
                        rule_id="R3",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"{req.tool_name} 调用完成，"
                            f"但检查点不满足: {req.checkpoint}"
                        ),
                    ))

        # ── R4-Dedup: coding-flow 声称新增但本轮无查重动作（**只记录、不拦截**）──
        # 设计归属：审查阶段（code-review-flow 的独立角色复核 —— docs/design/coding-flow.md
        # §六/§八）。产出守卫**不**对当前这轮回复当场拦截：会覆盖已生成回复的判定默认
        # 降级为记录（复盘 §五 P0-A、§七「拦截的代价必须被计价」）。
        # 判据三条件：完成式声明 + 本轮有执行痕迹 + 本轮无 search_files 调用。
        #   ② 本轮审计轨迹为空 ⇒ 这一轮没有做任何事（纯复述 / 整理轮）⇒ 不判「本轮新增」。
        #      零工具调用且含完成词的回复可以完全合法（复盘 §四）。
        if flow_name == "coding-flow" and audit_trail:
            claimed_new, evidence = _claims_new_code(response_text)
            if claimed_new and not _has_search_call(audit_trail):
                violations.append(GuardViolation(
                    severity=R4_SEVERITY,
                    rule_id="R4-Dedup",
                    step_id=1,
                    tool_name="search_files",
                    detail=(
                        "coding-flow 响应声称「新增/创建/实现了代码」，但本轮审计轨迹中"
                        "没有 search_files 调用记录——无法确认已查过现有代码是否已有等价实现。"
                        "（本项归审查阶段的独立角色复核，产出守卫只记录、不拦截。）"
                    ),
                    evidence=evidence,
                ))

        # ── R5-Claim：**纯措辞**的完成声明 ⇒ 只记录（P0-B 第 3 条）──
        # 「检查完了」「我发现了 N 个问题」而不给出任何对象 ⇒ **不下结论**：
        # 工作量可能更早轮次已经完成（复盘 §四），对象也没有 ⇒ 不拦截、不重跑。
        if not references:
            claimed, claim_evidence = claims_adjectival_completion(response_text)
            if claimed:
                violations.append(GuardViolation(
                    severity=ViolationSeverity.INFO,
                    rule_id="R5-Claim",
                    step_id=0,
                    tool_name=_CLAIM_TOOL_LABEL,
                    detail=(
                        "回复只给出完成式措辞、未给出任何可验证对象 ⇒ 只看措辞不下结论"
                        "（记录级；不调工具直接作答的第一道防线是 ToolUseEnforcer）。"
                    ),
                    evidence=claim_evidence,
                ))

        # ── 决策 · Decision ──
        criticals = [v for v in violations if v.severity == ViolationSeverity.CRITICAL]
        warnings = [v for v in violations if v.severity == ViolationSeverity.WARNING]

        # ── 审计日志 · Audit Log ──
        self._log_audit(
            session_id, flow_name, required, audit_trail, violations,
            response_text=response_text,
        )

        if criticals:
            return GuardResult(
                decision=GuardDecision.RETRY,
                violations=violations,
                audit_message=self._build_audit_message(criticals),
                retry_context=self._build_retry_context(criticals, flow_name),
                missing_steps=missing_steps,
            )
        elif warnings:
            return GuardResult(
                decision=GuardDecision.APPEND,
                violations=violations,
                appendix=self._build_appendix(warnings),
                missing_steps=missing_steps,
            )
        else:
            # PASS ⇒ 不拦截。但**判定要原样带出去**：非拦截级的违规（如记录级的
            # R4-Dedup / R5-Ref 的记录档）在这里丢掉的话，调用方与测试都看不见
            # 「判过什么」，等于把「只记录」变成「没记录」（复盘 §七「判定必须落审计」）。
            return GuardResult(
                decision=GuardDecision.PASS,
                violations=violations,
                missing_steps=missing_steps,
            )

    # ── 辅助方法 · Helpers ──

    def _fabricated_step_product(
        self,
        requirement: Any,
        response_text: str,
        blob: Optional[str],
    ) -> str:
        """步骤缺痕迹时，判「回复引用的**该步骤产物**是否真实存在」。

        通过条件（任一）：产物对象在本轮调用轨迹里有痕迹，或对象在系统里可解析
        （文件系统 / 版本控制）—— 后者正是「复盘与转述合法」的那条出路（复盘 §四）。

        Returns:
            判为编造时返回对象名；否则返回空串（= 不可证伪，不下结论）。
        """
        text = response_text or ""
        for obj in step_product_objects(requirement):
            if obj not in text:
                continue
            ref = Reference(kind=KIND_PATH, value=obj)
            if blob and covered_by_trail(ref, blob):
                continue
            if self._resolver.resolve(ref):
                continue
            return obj
        return ""

    def _find_in_trail(self, audit_trail: Optional[list], tool_name: str) -> Any:
        """在审计追踪中查找指定工具的调用记录。从最近开始。"""
        for call in reversed(audit_trail or []):
            if getattr(call, 'tool_name', '') == tool_name:
                return call
        return None

    def _evaluate_checkpoint(self, result: Any, checkpoint: str) -> bool:
        """粗略评估检查点条件（简单字符串匹配）。"""
        if result is None:
            return False
        result_str = str(result).lower()
        checkpoint_lower = checkpoint.lower()

        if "status: ok" in checkpoint_lower or "status:ok" in checkpoint_lower:
            return "ok" in result_str or '"status":"ok"' in result_str.replace(" ", "")
        if "status: success" in checkpoint_lower:
            return "success" in result_str
        if "非空" in checkpoint or "non-empty" in checkpoint_lower:
            return bool(result_str.strip())
        if "返回" in checkpoint or "return" in checkpoint_lower:
            keywords = re.findall(r'["\']?(\w+)["\']?', checkpoint)
            return any(kw.lower() in result_str for kw in keywords if len(kw) > 2)

        return True  # 无法评估 → 默认通过（避免误判）

    def _build_audit_message(self, criticals: list[GuardViolation]) -> str:
        """构建展示给用户的审计消息 · Audit message for user."""
        violations_desc = "；".join(
            f"{v.tool_name}: {v.detail[:80]}" for v in criticals
        )
        return (
            f"⚠️ **自查：工具调用日志未通过** · Audit Failed\n"
            f"{violations_desc}\n"
            f"正在重新检查… · Re-checking…"
        )

    def _build_retry_context(
        self, criticals: list[GuardViolation], flow_name: str
    ) -> str:
        """构建注入给 Agent 的重试上下文 · Retry feedback for Agent."""
        lines = [
            "## ⚠️ 工具调用审计结果 · Tool Call Audit Result",
            "",
            f"你在执行「{flow_name}」流程时，以下工具调用的审计未通过：",
            "",
        ]
        for v in criticals:
            lines.append(f"- **{v.rule_id}** — {v.detail}")
            if v.evidence:
                lines.append(f"  > 你的回复中声称: 「{v.evidence}」")
        lines.extend([
            "",
            "**请重新处理，确保：**",
            "1. 实际调用所有要求的工具（不是描述你会调用，是真正调用）",
            "2. 验证工具返回结果后再在回复中声称完成",
            "3. 如果工具调用失败，如实报告失败，不要编造成功结果",
            "",
            "这是你的第二次（也是最后一次）机会。请如实处理。",
        ])
        return "\n".join(lines)

    def _build_appendix(self, warnings: list[GuardViolation]) -> str:
        """构建 WARN 时的追加文本。"""
        lines = [
            "---",
            "## ⚠️ 流程提醒 · Flow Reminder",
        ]
        for v in warnings:
            lines.append(f"- {v.detail}")
        return "\n".join(lines)

    def _log_audit(
        self,
        session_id: str,
        flow_name: str,
        required: list,
        audit_trail: Optional[list],
        violations: list[GuardViolation],
        response_text: str = "",
    ) -> None:
        """Write audit log for each required tool call · 为每个必需工具调用写审计日志。

        被判定违规时，同时留一份**回复的截断副本**（``response_excerpt``）——
        「没有审计记录的拦截无法复盘，等同于不可维护」（复盘 §七）；原文副本让
        事后能直接看到是哪个词触发的（复盘 §二「不可诊断」）。

        Non-blocking — failures are silently ignored.
        """
        if not self._audit_logger or not session_id:
            return

        audit_trail = audit_trail or []

        # 判定违规时的原文截断副本（只在有违规的行上写，避免审计库被回复正文灌满）
        excerpt = (response_text or "")[:_VIOLATION_EXCERPT_CHARS]

        # Build a set of tool names with violations for quick lookup
        violated_tools: dict[str, list[GuardViolation]] = {}
        for v in violations:
            violated_tools.setdefault(v.tool_name, []).append(v)

        try:
            for req in required:
                tool_name = req.tool_name
                tool_violations = violated_tools.get(tool_name, [])

                if tool_violations:
                    # Has violations → log with details
                    for v in tool_violations:
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=False,
                            error=v.detail,
                            violations=[{
                                "rule_id": v.rule_id,
                                "severity": v.severity.value,
                                "detail": v.detail,
                                "evidence": v.evidence,
                            }],
                            response_excerpt=excerpt,
                        )
                else:
                    # No violations → check if tool was called successfully
                    actual_call = self._find_in_trail(audit_trail, tool_name)
                    if actual_call and getattr(actual_call, 'success', False):
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=True,
                            error="",
                            violations=[],
                        )
                    elif actual_call:
                        # Tool called but failed (no R2 claim detected)
                        error_msg = getattr(actual_call, 'error', 'unknown')
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=False,
                            error=str(error_msg),
                            violations=[],
                        )

            # ── R4-Dedup 等非 manifest 工具违规：单独落审计 ──
            # 违规涉及的工具不在 required 列表时（如 R4 的 search_files），
            # 上面的 required 循环不会写到 → 这里兜底补一条。
            required_names = {req.tool_name for req in required}
            for v in violations:
                if v.tool_name in required_names:
                    continue  # 已由 required 循环记录
                self._audit_logger.log(
                    session_id=session_id,
                    flow_name=flow_name,
                    tool_name=v.tool_name,
                    success=False,
                    error=v.detail,
                    violations=[{
                        "rule_id": v.rule_id,
                        "severity": v.severity.value,
                        "detail": v.detail,
                        "evidence": v.evidence,
                    }],
                    response_excerpt=excerpt,
                )
        except Exception:
            pass  # 审计日志写入失败不阻塞主流程 · Audit log failure is non-blocking


# ═══════════════════════════════════════════════════════
# 审计日志持久化器 · Audit Log Persistence
# ═══════════════════════════════════════════════════════

#: 违规原文副本的截断长度 —— 够复盘「哪个词触发的」，又不至于把审计库灌满
_VIOLATION_EXCERPT_CHARS = 500


class AuditLogger:
    """审计日志持久化器 · Audit Log Persistence.

    Writes Guard check results to SQLite for diagnostics and traceability.
    Non-blocking — failures do not affect the main flow.
    Auto-cleans records older than 30 days on log() calls.

    Table: tool_call_audit
      session_id       TEXT     — 会话 ID · Session identifier
      flow_name        TEXT     — 流程名称 · Flow name from FlowManifest
      tool_name        TEXT     — 工具名称 · Tool name
      success          INTEGER  — 0/1 — 工具调用是否成功 · Whether the tool call succeeded
      error            TEXT     — 错误信息 · Error message (empty if success)
      violations       TEXT     — JSON array of GuardViolation dicts
      response_excerpt TEXT     — 违规时被判定的回复原文（截断副本）· Truncated reply copy
      created_at       TEXT     — ISO 8601 timestamp
    """

    TABLE_NAME = "tool_call_audit"
    RETENTION_DAYS = 30

    def __init__(self, db_path: str):
        self._db_path = os.path.expanduser(db_path)
        self._ensure_table()
        self._last_cleanup = 0.0  # 上次清理时间戳 · Last cleanup timestamp

    def _ensure_table(self) -> None:
        """Create the audit table if it doesn't exist · 创建审计表（如不存在）。"""
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.TABLE_NAME} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    flow_name TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL,
                    success INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    violations TEXT NOT NULL DEFAULT '[]',
                    response_excerpt TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            # ⚠️ ``CREATE TABLE IF NOT EXISTS`` 是**静默**的：老库的形状不会被改写
            #    ⇒ 后加的列必须显式补（先 PRAGMA 判列，再 ALTER；幂等）。
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({self.TABLE_NAME})")}
            if "response_excerpt" not in cols:
                conn.execute(
                    f"ALTER TABLE {self.TABLE_NAME} "
                    "ADD COLUMN response_excerpt TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_audit_session
                ON {self.TABLE_NAME}(session_id)
            """)
            conn.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_audit_created
                ON {self.TABLE_NAME}(created_at)
            """)
            conn.commit()
            conn.close()
        except Exception:
            pass  # 表创建失败不阻塞 · Table creation failure is non-blocking

    def log(
        self,
        session_id: str,
        flow_name: str,
        tool_name: str,
        success: bool,
        error: str = "",
        violations: list[dict] | None = None,
        response_excerpt: str = "",
    ) -> None:
        """Write one audit record · 写入一条审计记录。

        Non-blocking — silently ignores all errors.
        """
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute(
                f"""INSERT INTO {self.TABLE_NAME}
                    (session_id, flow_name, tool_name, success, error, violations,
                     response_excerpt)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    flow_name,
                    tool_name,
                    1 if success else 0,
                    error,
                    json.dumps(violations or [], ensure_ascii=False),
                    response_excerpt or "",
                ),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass  # 写入失败不阻塞主流程 · Write failure is non-blocking

        # Periodic cleanup — once per hour
        now = time.time()
        if now - self._last_cleanup > 3600:
            self._last_cleanup = now
            self.cleanup()

    def cleanup(self, retention_days: int = RETENTION_DAYS) -> int:
        """Delete records older than retention_days · 清理过期记录。

        Returns number of deleted rows.
        """
        try:
            conn = sqlite3.connect(self._db_path)
            cursor = conn.execute(
                f"""DELETE FROM {self.TABLE_NAME}
                    WHERE created_at < datetime('now', ?)""",
                (f"-{retention_days} days",),
            )
            deleted = cursor.rowcount
            conn.commit()
            conn.close()
            return deleted
        except Exception:
            return 0


# ═══════════════════════════════════════════════════════
# 审计器装配 · Audit Logger Wiring
# ═══════════════════════════════════════════════════════

#: 进程级审计器缓存（同一路径复用同一实例，避免每条消息重建表 / 重建索引）
_AUDIT_LOGGERS: dict[str, AuditLogger] = {}


def default_audit_db_path() -> str:
    """默认审计库路径 —— 与 SelfGuard **同一个库**（``SHEPHERD_AUDIT_DB_PATH`` 可覆盖）。

    判定与其它审计事件（``tool_audit`` / ``self_guard_events`` …）同库，事后可联查。
    """
    from shepherd.security.self_guard import audit_db_path

    return audit_db_path()


def get_audit_logger(db_path: str | None = None) -> AuditLogger:
    """取审计器（按路径缓存）· Cached ``AuditLogger``.

    ``PostLoopGuard`` 的判定要落在 ``tool_call_audit``；路径解析沿用 SelfGuard 的
    口径（``SHEPHERD_AUDIT_DB_PATH`` → ``~/.shepherd/data/audit.db``）。

    父目录不存在的先建（与 ``security.audit.create_audit_logger`` 同一处置）——
    否则 sqlite 打不开库、写库失败又被静默吞掉 ⇒ 又回到「判定实测 0 行」。
    """
    path = os.path.expanduser(db_path or default_audit_db_path())
    logger = _AUDIT_LOGGERS.get(path)
    if logger is None:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        logger = AuditLogger(path)
        _AUDIT_LOGGERS[path] = logger
    return logger
