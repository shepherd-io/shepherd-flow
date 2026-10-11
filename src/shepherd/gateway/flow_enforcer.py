"""Flow Enforcer — keyword scanner + rule engine.

Scans inbound user messages for trigger patterns and returns matching
FlowRules.  The Gateway injects INJECT_SKILL results into the agent
context and instructs the agent to follow RUN_FLOW process templates
with checkpoint-verified tool calls.

Design: docs/design/flow-engine.md（关键词触发与流程激活）
Design: docs/design/coding-flow.md（流程骨架与检查点）

Flow triggers 自声明（L1 触发自声明规格 ）：

- **单一事实源 = 技能 frontmatter**：process 型技能 SKILL.md 声明
  ``process_contract.triggers``（patterns + priority + domains），
  FlowEnforcer 通过 FlowScanner 自动注册 —— 新增 Flow 不再改本文件。
- **存量 RUN_FLOW flow 已全量迁移**：触发词原样搬进
  各自 frontmatter，行为不变；引擎层仅常驻 INJECT_SKILL 规则
  （_INJECT_RULES：shepherd-story / shepherd-flute，knowledge 型无法自声明）。
- **优先级排序**：规则顺序 = priority 数值（越大越先匹配），替代数组顺序。
  核心内置 flow 90-100 / 一般 10-20 / 第三方 <10。
- **护栏保留**：HTTP 500 组合触发词（_STATUS_CODE_500_PATTERN）与领域清单
  从规则（_BUG_FIX_DOMAIN_RULES）是「非 flow 触发逻辑」，继续留在引擎层；
  bug-fix-flow 无论来自 frontmatter 还是回退表都挂载同一套 companion 从规则。
- **AUTO_STORY_FLOWS / FLOW_SELECTOR_OPTIONS 派生**：见
  ``FlowEnforcer.auto_story_flows`` / ``build_flow_selector_options()``，
  调用方（run_feishu）不再手写平行列表。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Optional

from ..paths import get_skills_dir, get_user_skills_dir


class Action(Enum):
    """What to do when a rule matches."""
    RUN_FLOW = auto()       # Trigger a ProcessEngine template (checkpoint-verified)
    INJECT_SKILL = auto()   # Inject a skill reference into agent context


@dataclass
class DomainChecklistRule:
    """从规则 · Companion rule — 主规则命中后按领域词选择配套清单技能。

    主从规则链（领域清单规格）：
    - 主规则（FlowRule）负责「是不是 bug 排查场景」→ 触发骨架流程
    - 从规则（本类）负责「是什么领域的 bug」→ 只做清单选择，不单独触发流程
    - 从规则只在主规则命中后评估，杜绝「只来清单不跑流程」的错配

    Attributes:
        domain: 领域名（frontend/backend/performance/concurrency/data）。
        pattern: 领域词 regex（命中即认为该领域）。
        checklist_skill: 配套清单技能名（如 backend-debug-checklist）。
    """
    domain: str
    pattern: re.Pattern
    checklist_skill: str

    @classmethod
    def from_raw(cls, domain: str, raw_pattern: str, checklist_skill: str) -> "DomainChecklistRule":
        return cls(
            domain=domain,
            pattern=re.compile(raw_pattern, re.IGNORECASE),
            checklist_skill=checklist_skill,
        )


@dataclass
class FlowRule:
    """A single keyword → action mapping.

    Attributes:
        pattern: Compiled regex to match against user text.
        action: RUN_FLOW or INJECT_SKILL.
        target: Flow template name (for RUN_FLOW) or skill name (for INJECT_SKILL).
        description: Human-readable explanation (shown to agent).
        companion_domains: 从规则表（主从规则链）。主规则命中后按领域词选择
            配套清单技能注入；非空时从规则仅在主规则命中后评估。
        priority: 数值优先级，越大越先匹配（spec：核心内置 90-100 / 一般
            10-20 / 第三方 <10；默认 10）。替代旧的数组顺序语义。
        auto_story: RUN_FLOW 唯一命中时是否自动建 Story（ 新字段，
            frontmatter 未声明默认 True；工具型 flow 显式 False）。
        domains: 领域标签（小写英文，供 Skill Graph / 未来语义层）。
        source: legacy（内置回退表）| frontmatter（技能自声明）。
        trigger_id: frontmatter trigger 组 id（source=frontmatter 时有效）。
        mask_terms: **专名遮蔽**词表（R1）—— 扫描前先把这些专名整体遮蔽成等长占位符，
            再跑本规则的正则。来源 = 技能目录内 sibling 文件 ``proper-nouns.txt``
            （见 ``skills.flow_scanner.load_proper_nouns``）。空 = 不遮蔽。
        weak_pattern: **弱 pattern**（frontmatter ``weak_patterns``，与强 pattern 互斥求值）——
            强 pattern 不命中时才试它。命中即 ``FlowMatch.low_confidence=True``：
            只说明「消息提到了这件事」，**不说明用户要求开工**。能力保留（照样匹配、
            照样注入知识），但确认闸门不据此直通全套 Phase，绑定层不据此自动绑定流程。
    """

    pattern: re.Pattern
    action: Action
    target: str
    description: str = ""
    companion_domains: list[DomainChecklistRule] = field(default_factory=list)
    priority: int = 10
    auto_story: bool = True
    domains: list[str] = field(default_factory=list)
    source: str = "legacy"
    trigger_id: str = ""
    mask_terms: list[str] = field(default_factory=list)
    weak_pattern: Optional[re.Pattern] = None

    @classmethod
    def from_raw(
        cls,
        raw_pattern: str,
        action: Action,
        target: str,
        description: str = "",
        companion_domains: Optional[list[DomainChecklistRule]] = None,
        priority: int = 10,
        auto_story: bool = True,
        domains: Optional[list[str]] = None,
        source: str = "legacy",
        trigger_id: str = "",
        mask_terms: Optional[list[str]] = None,
        weak_pattern: Optional[re.Pattern] = None,
    ) -> "FlowRule":
        """Create a FlowRule from a raw regex string."""
        return cls(
            pattern=re.compile(raw_pattern, re.IGNORECASE),
            action=action,
            target=target,
            description=description or f"{action.name}: {target}",
            companion_domains=companion_domains or [],
            priority=priority,
            auto_story=auto_story,
            domains=domains or [],
            source=source,
            trigger_id=trigger_id,
            mask_terms=list(mask_terms or []),
            weak_pattern=weak_pattern,
        )


@dataclass
class FlowMatch:
    """Result of scanning text against rules.

    Attributes:
        rule: The matched FlowRule.
        matched_text: The substring that triggered the match（**原文**切片，专名未被替换）。
        companion_skills: 主从规则链选中的清单技能名列表（主规则命中后由从规则
            领域词选择，最多一个 + 上下文注明可切换）。
        companion_note: 多领域词命中时的说明（告诉 Agent 已按优先级选用哪个、
            如需其他请说明）。
        span: 命中区间 ``(start, end)`` —— **原文坐标**（专名遮蔽是等长替换，
            两个坐标系一一对应）。调用方据此判断「命中后面还跟着什么」
            （如「…智能体**框架**」= 目标词只是定语 ⇒ 置信门禁用）。
        proper_noun_masked: 本次扫描是否发生了**专名遮蔽**（文本级，R1）——
            为 True 说明这条消息里有团队专名，命中结论可能受专名影响 ⇒
            不要直通全套 Phase（确认闸门会降级为「裸容器 + 反问」）。
        low_confidence: 本次命中来自**弱 pattern**（``FlowRule.weak_pattern``，R1'）——
            为 True 说明命中的只是「语境无关的孤立词」（「归档」「清理」「维护」…），
            只代表**提到了这件事**，不代表**用户要求开工**。确认闸门不据此直通全套；
            绑定层（``flow.match_flows``）不据此自动绑定流程；动作指令闸门据此可直接
            判定「不建 Story」（句首动作动词 + 无创建语义）。
    """

    rule: FlowRule
    matched_text: str = ""
    companion_skills: list[str] = field(default_factory=list)
    companion_note: str = ""
    span: tuple[int, int] = (0, 0)
    proper_noun_masked: bool = False
    low_confidence: bool = False


# ── HTTP 状态码组合触发词 · HTTP status code combination trigger ──
# 决策记录 (2026-08-21)：数字不适合直接作词边界，需要上下文词辅助。
# 只有「错误 500」「Code 500」「接口 500」「500 报错」这类代表 HTTP 状态码
# 含义的组合才触发 bug-fix-flow；「500 行代码」「500 元」「1500」等裸数字不触发。
# (?<!\d)/(?!\d) 数字边界防护：防止「错误 1500」「1500 了」里嵌的 500 误触发。
# API 是接口的英文对等（bilingual parity），backend 从规则原词表即有 API。
_STATUS_CODE_500_PATTERN = (
    r"(?:错误|报错|出错|异常|故障|状态码|接口|API|返回|HTTP|Code|code)"
    r"\s*[:：]?\s*(?<!\d)500(?!\d)"
    r"|(?<!\d)500(?!\d)\s*(?:错误|报错|出错|异常|故障|了)"
)

# ── 领域清单从规则表 · Domain checklist companion rules ──────
# 顺序 = 优先级：多领域词同时命中时取第一个（frontend → backend → performance → concurrency → data）
_BUG_FIX_DOMAIN_RULES: list[DomainChecklistRule] = [
    DomainChecklistRule.from_raw(
        "frontend", r"前端|页面|UI|样式|渲染|浏览器|控制台|白屏", "frontend-debug-checklist",
    ),
    DomainChecklistRule.from_raw(
        "backend", rf"接口|API|{_STATUS_CODE_500_PATTERN}|请求|响应|后端|服务|日志", "backend-debug-checklist",
    ),
    DomainChecklistRule.from_raw(
        "performance", r"性能|慢|卡顿|耗时|延迟|瓶颈", "performance-debug-checklist",
    ),
    DomainChecklistRule.from_raw(
        "concurrency", r"并发|死锁|竞态|线程|锁", "concurrency-debug-checklist",
    ),
    DomainChecklistRule.from_raw(
        "data", r"数据|数据库|DB|查询|迁移|脏数据", "data-debug-checklist",
    ),
]

# 内置护栏 = 需要挂载到 bug-fix-flow 的 companion 从规则（无论规则来源）。
# bug-fix-flow 主规则（frontmatter 或 legacy）命中后按领域词选清单注入。
_COMPANION_BY_TARGET: dict[str, list[DomainChecklistRule]] = {
    "bug-fix-flow": _BUG_FIX_DOMAIN_RULES,
}


# ── 引擎常驻 INJECT 规则 · Engine-resident INJECT rules ────────────
# 仅保留 INJECT_SKILL（shepherd-story / shepherd-flute）：这两个 target 是
# knowledge 型技能（shepherd_category: knowledge），不经过 process_contract.triggers
# 自声明路径（该路径只产出 RUN_FLOW）。作为引擎层「非 flow 触发逻辑」常驻。
#
# 存量 RUN_FLOW flow 的触发词已全量迁入各自 SKILL.md
# frontmatter process_contract.triggers，
# 引擎不再维护回退表（单一事实源 = 技能 frontmatter）。
_INJECT_RULES: list[FlowRule] = [
    FlowRule.from_raw(
        r"Story|story|需求单|需求|任务|待办|待办项|todo|TODO|执行项|事项|未完成|没完成|还没做|进行中|进度|项目|工程|清单|列表|查看.*任务|我的.*任务|还有什么|还要做",
        Action.INJECT_SKILL,
        "shepherd-story",
        "Story 操作指南 — 创建/查看/绑定/推进/完成",
        priority=21,
        auto_story=False,
    ),
    FlowRule.from_raw(
        r"牧笛|flute|上报|通知.*羊|告诉.*羊|跨智能体",
        Action.INJECT_SKILL,
        "shepherd-flute",
        "牧笛跨智能体通信 — 向其他智能体上报问题、分配任务",
        priority=19,
        auto_story=False,
    ),
]

# 优先级（数值语义保留供参考；实际规则均从 frontmatter 加载）：
#   100 test-flow · 97 bug-fix-flow · 96 ops-flow · 95 coding-flow
#   90 prototype-flow · 89 architecture-review-flow        （核心/主流程 90-100）
#   21 shepherd-story(INJECT) · 19 shepherd-flute(INJECT)
#   16 create-flow · 15 shared-memory-write-flow · 14 shared-memory-read-flow
#   13 memory-confirm-flow · 12 create-feishu-doc-flow
#   10 code-review-flow                                    （一般 10-20）
#   新增: 18 migrate-agent-flow · 17 create-agent-flow  （一般 10-20）

# 规则顺序语义 = priority 降序（替代数组顺序）：
# 同 priority 保持定义序（Python 稳定排序）。排序在 build 时执行一次。


# ── 派生投影 · Derived projections ────────────────────────────────
# AUTO_STORY_FLOWS / FLOW_SELECTOR_OPTIONS 的唯一事实源 = 规则表本身。
# run_feishu 不再手写平行集合。

# 分析型 flow：只读分析、不自动建 Story，但裸 Story 选 Flow 时应可见
#（与 coding Side B / story(action='create', flow=...) 的绑定语义一致）。
_ANALYSIS_SELECTOR_FLOWS = frozenset({"architecture-review-flow"})


def sort_rules_by_priority(rules: list[FlowRule]) -> list[FlowRule]:
    """按 priority 降序排序（同 priority 保持传入顺序 = 稳定）。"""
    return sorted(rules, key=lambda r: -r.priority)


def selector_label(rule: FlowRule) -> str:
    """短标签（selector 文本用）：description 第一句（— 之前），去尾部噪音。"""
    desc = rule.description.split("—")[0].strip()
    return desc or rule.target


def build_flow_selector_options(rules: list[FlowRule]) -> str:
    """派生 FLOW_SELECTOR_OPTIONS 候选文本（从规则 description 实时生成）。

    成员 = RUN_FLOW 且（auto_story=True 或分析型 flow）。顺序 = priority 降序。
    """
    members = [
        r for r in rules
        if r.action == Action.RUN_FLOW
        and (r.auto_story or r.target in _ANALYSIS_SELECTOR_FLOWS)
    ]
    parts = "、".join(f"{r.target}（{selector_label(r)}）" for r in members)
    return f"可选 Flow：{parts}"


# ── 专名遮蔽 · Proper-noun masking (R1) ───────────────────────────

# 占位符：等长替换（每个字符换成一个 U+FFFD），保证「遮蔽后文本」与「原文」坐标一一对应
# —— 命中区间可原样映射回原文，`FlowMatch.matched_text` / `span` 仍是原文的。
PROPER_NOUN_MASK = "\ufffd"


def mask_proper_nouns(text: str, terms: Optional[list[str]] = None) -> tuple[str, bool]:
    """把专名**整体**遮蔽成等长占位符，返回 (遮蔽后文本, 是否发生遮蔽)。

    R1 的结构性误伤是「专名内部的触发词」：「新建一个我们**牧羊人智能体框架**的项目」里
    「智能体」只是专名的零件，真实宾语是「项目」。遮蔽后再跑 pattern ⇒ 专名不再提供
    触发词 ⇒ 零命中。词表来自技能目录内的 ``proper-nouns.txt``（可维护，非硬编码进正则）。

    Args:
        text: 原文。
        terms: 词表（长词优先，调用方已排序亦可 —— 本函数内部按长度降序再排一次）。

    Returns:
        (遮蔽后文本, 是否发生遮蔽)。``terms`` 为空 / 原文为空 ⇒ 原样返回 + False。
    """
    masked = text or ""
    cleaned = {str(t).strip() for t in (terms or []) if str(t).strip()}
    if not masked or not cleaned:
        return masked, False
    hit = False
    for term in sorted(cleaned, key=len, reverse=True):
        if term in masked:
            masked = masked.replace(term, PROPER_NOUN_MASK * len(term))
            hit = True
    return masked, hit


# ── Enforcer class ───────────────────────────────────────────────

def _compile_frontmatter_rules(skill_dirs: Optional[list[str]] = None) -> list[FlowRule]:
    """从技能 frontmatter 扫描并编译 FlowRule。

    skill_dirs 缺省 → [用户级技能目录 L2, 框架内置技能目录 L1]（高层优先）。
    解析失败/校验不过 → 该技能降级为不触发 + 告警日志，不阻塞其他 flow。
    """
    from ..skills.flow_scanner import FlowScanner

    # 护栏重叠检测基准 = 引擎常驻 INJECT 规则（RUN_FLOW 单一事实源 = frontmatter）
    legacy_raw = [r.pattern.pattern for r in _INJECT_RULES]
    scanner = FlowScanner(
        skill_dirs=skill_dirs or [get_user_skills_dir(), get_skills_dir()],
        legacy_raw_patterns=legacy_raw,
    )
    report = scanner.scan()

    for issue in report.warnings:
        print(f"[flow-enforcer] ⚠️ {issue}", flush=True)
    for issue in report.errors:
        print(f"[flow-enforcer] ⚠️ trigger 声明被跳过（该 flow 不触发）: {issue}", flush=True)

    rules: list[FlowRule] = []
    for t in report.rules:
        combined = "|".join(f"(?:{p})" for p in t.patterns)
        weak_raw = list(getattr(t, "weak_patterns", []) or [])
        try:
            rules.append(FlowRule.from_raw(
                combined,
                Action.RUN_FLOW,
                t.skill,
                description=t.description,
                companion_domains=list(_COMPANION_BY_TARGET.get(t.skill, [])),
                priority=t.priority,
                auto_story=t.auto_story,
                domains=t.domains,
                source="frontmatter",
                trigger_id=t.trigger_id,
                # 专名遮蔽词表（技能目录 sibling 文件）随规则编译进引擎
                mask_terms=list(getattr(t, "mask_terms", []) or []),
                # 弱 pattern（语境无关的孤立词）：命中 → FlowMatch.low_confidence=True
                weak_pattern=(
                    re.compile("|".join(f"(?:{p})" for p in weak_raw), re.IGNORECASE)
                    if weak_raw else None
                ),
            ))
        except re.error:
            continue  # 单条坏规则静默丢弃（validator 已告警）
    return rules


def build_default_rules(skill_dirs: Optional[list[str]] = None) -> list[FlowRule]:
    """构建默认规则集 = 技能自声明（frontmatter）⊕ 引擎常驻 INJECT 规则。

    存量 RUN_FLOW flow 已全量迁移到 frontmatter；INJECT_SKILL 规则
    （shepherd-story / shepherd-flute）无法经 frontmatter 表达，引擎层常驻。

    Returns:
        按 priority 降序排列的规则列表。
    """
    frontmatter = _compile_frontmatter_rules(skill_dirs)
    merged = frontmatter + list(_INJECT_RULES)
    return sort_rules_by_priority(merged)


class FlowEnforcer:
    """Scans user text and returns matching FlowRules.

    Usage in Gateway on_msg():
        enforcer = FlowEnforcer()
        matches = enforcer.scan(user_text)

        for m in matches:
            if m.rule.action == Action.INJECT_SKILL:
                context_builder.inject_skill(m.rule.target)
            elif m.rule.action == Action.RUN_FLOW:
                context_builder.inject_flow_instruction(m.rule.target)

    The injected flow instruction tells the agent:
      "You MUST follow the '{target}' process template.
       Step 1 is mandatory — call the specified tool and verify the
       checkpoint before claiming success."
    """

    # 默认规则集缓存（build_default_rules 有目录 IO，只算一次）
    _default_cache: list[FlowRule] | None = None
    _default_cache_dirs: tuple[str, ...] | None = None

    def __init__(
        self,
        rules: Optional[list[FlowRule]] = None,
        skill_dirs: Optional[list[str]] = None,
    ) -> None:
        """rules 缺省 → 从技能扫描 + 内置回退表构建默认规则集。

        skill_dirs: 自定义扫描目录（测试/多部署用）；传 None 用默认 L2+L1。
        """
        if rules is not None:
            self._rules = sort_rules_by_priority(rules)
            return
        dirs = tuple(skill_dirs) if skill_dirs is not None else None
        if dirs is not None:
            self._rules = build_default_rules(skill_dirs)
        else:
            self._rules = self._default_rules()

    @classmethod
    def _default_rules(cls) -> list[FlowRule]:
        if cls._default_cache is None:
            cls._default_cache = build_default_rules()
        return list(cls._default_cache)

    @classmethod
    def reset_default_cache(cls) -> None:
        """清空默认规则集缓存（测试改环境/目录后调用）。"""
        cls._default_cache = None
        cls._default_cache_dirs = None

    def scan(self, text: str) -> list[FlowMatch]:
        """Scan *text* against all rules.  Returns matches sorted by priority.

        同一 target 多 trigger 组命中 → 只保留最高 priority 的那条（避免自造多命中）。
        主从规则链：主规则（RUN_FLOW）命中后，若配置了 companion_domains，
        按领域词从从规则表选清单注入 FlowMatch.companion_skills。
        从规则只在主规则命中后评估——主规则未命中时从规则不注入（杜绝只来清单不跑流程）。

        **专名遮蔽**（R1）：带 ``mask_terms`` 的规则先用遮蔽后的文本匹配（专名整体替换成
        等长占位符）；命中区间映射回原文（等长 ⇒ 坐标一致），并把「本条消息发生过遮蔽」
        记进 ``FlowMatch.proper_noun_masked``（供确认闸门降级判定）。

        **弱 pattern**（R1'）：强 pattern 不命中时才试 ``rule.weak_pattern``，命中同样返回
        （能力不丢），但标记 ``FlowMatch.low_confidence=True`` —— 语境无关的孤立词只代表
        「提到了」，不代表「要求开工」；确认闸门/绑定层据此降级，不自动开工。
        """
        if not text:
            return []

        matches: list[FlowMatch] = []
        seen_targets: set[str] = set()
        for rule in self._rules:
            if rule.target in seen_targets:
                continue
            masked_text, masked_hit = mask_proper_nouns(text, rule.mask_terms)
            m = rule.pattern.search(masked_text)
            weak_hit = False
            if m is None and rule.weak_pattern is not None:
                # 弱 pattern 兜底：能力保留，但对调用方明示「这是弱信号」
                m = rule.weak_pattern.search(masked_text)
                weak_hit = m is not None
            if m:
                seen_targets.add(rule.target)
                match = FlowMatch(
                    rule=rule,
                    # ① 遮蔽是等长替换 ⇒ 同一坐标在原文里是**原文片段**（专名可读）
                    matched_text=text[m.start():m.end()],
                    span=(m.start(), m.end()),
                    # ② 文本级标记：本条消息里是否发生了专名遮蔽
                    proper_noun_masked=masked_hit,
                    # ③ 弱 pattern 命中：只代表「提到了」，不代表「要求开工」
                    low_confidence=weak_hit,
                )
                # 主从规则链：主规则命中后评估从规则（领域清单选择）
                if rule.companion_domains:
                    self._attach_companion_skill(match, text)
                matches.append(match)
        return matches

    @staticmethod
    def _attach_companion_skill(match: FlowMatch, text: str) -> None:
        """从规则评估 · Evaluate companion domain rules.

        只在主规则命中后调用。按从规则表顺序（= 优先级）取第一个命中的领域，
        多领域词同时命中时上下文注明可切换。
        """
        hit_domains: list[DomainChecklistRule] = []
        for dr in match.rule.companion_domains:
            if dr.pattern.search(text):
                hit_domains.append(dr)

        if not hit_domains:
            return

        # 按映射表顺序取第一个
        chosen = hit_domains[0]
        match.companion_skills.append(chosen.checklist_skill)

        # 多领域词命中 → 注明已按优先级选用，可切换
        if len(hit_domains) > 1:
            other_names = "、".join(
                f"{d.checklist_skill}" for d in hit_domains[1:]
            )
            match.companion_note = (
                f"检测到多个领域词，已按优先级选用 {chosen.checklist_skill}，"
                f"如需其他请说明（其他候选：{other_names}）"
            )
        else:
            match.companion_note = (
                f"已根据领域词选用 {chosen.checklist_skill}，"
                f"按该清单逐项检查。"
            )

    def scan_with_manifest(self, text: str) -> tuple[list[FlowMatch], list[Any]]:
        """扫描文本并返回 (matches, manifests) — 防幻觉。

        与 scan() 相同但额外为每个 RUN_FLOW 匹配生成 FlowManifest。
        Same as scan() but also builds FlowManifest for each RUN_FLOW match.

        Returns:
            (flow_matches, manifests): 匹配列表 + 对应的 FlowManifest 列表
        """
        from shepherd.gateway.flow_manifest import build_manifest_from_flow

        flow_matches = self.scan(text)
        manifests: list[Any] = []

        for fm in flow_matches:
            if fm.rule.action == Action.RUN_FLOW:
                manifest = build_manifest_from_flow(fm.rule.target)
                if manifest is not None:
                    manifests.append(manifest)

        return flow_matches, manifests

    @property
    def rules(self) -> list[FlowRule]:
        """Return the configured rule set (read-only, priority-sorted)."""
        return list(self._rules)

    @property
    def auto_story_flows(self) -> frozenset[str]:
        """派生 AUTO_STORY_FLOWS：RUN_FLOW 且 auto_story=True。

        规则来源（frontmatter / 过渡回退表）已统一携带 auto_story 语义；
        调用方投影一次即可，无需手工维护平行集合。
        """
        return frozenset(
            r.target for r in self._rules
            if r.action == Action.RUN_FLOW and r.auto_story
        )

    def build_flow_selector_options(self) -> str:
        """派生 FLOW_SELECTOR_OPTIONS 候选文本（本规则集实时生成）。"""
        return build_flow_selector_options(self._rules)


# ── Flow instruction builder ─────────────────────────────────────

def _load_flow_from_skill_md(flow_name: str, workspace_path: str = "") -> str | None:
    """尝试从 SKILL.md 加载流程步骤，返回格式化的 Agent 指令。
    通过 ProcessEngine 的 parse_template_from_skill_md() 解析 HTML 注释
    中的 PROCESS_STEPS 块。如果技能文件存在且解析成功，返回结构化指令；
    否则返回 None，由调用方回退到硬编码指令。

    workspace_path: 若提供，会将 Step 输出中的相对路径（如 context/、prd/）
    替换为绝对路径（如 $SHEPHERD_WORKSPACE/context/），确保压缩后不丢失。
    """
    import re as _re
    skill_dirs = [
        get_user_skills_dir(),
        get_skills_dir(),
    ]
    for base in skill_dirs:
        skill_path = os.path.join(base, flow_name, "SKILL.md")
        if os.path.isfile(skill_path):
            try:
                from shepherd.process.template import parse_template_from_skill_md
                template = parse_template_from_skill_md(skill_path)
                if template and template.steps:
                    lines = [
                        f"【{template.name} — ProcessEngine 强制执行】",
                        f"你必须严格按以下 {len(template.steps)} 个步骤操作，每步完成后验证检查点：",
                        "",
                    ]
                    for step in template.steps:
                        lines.append(f"### Step {step.id}: {step.action}")
                        if step.output:
                            output_desc = step.output.get("description", "")
                            if output_desc:
                                # 若提供 workspace_path，将相对子目录替换为绝对路径
                                if workspace_path:
                                    output_desc = _re.sub(
                                        r'\b(context|prd|handoff|reviews|proto|projects)/',
                                        rf'{workspace_path}/\1/',
                                        output_desc
                                    )
                                lines.append(f"- 输出: {output_desc}")
                        if step.checkpoint and step.checkpoint.conditions:
                            lines.append(f"- 检查点 ✅: {'; '.join(step.checkpoint.conditions)}")
                        lines.append("")
                    lines.append("以上步骤由 ProcessEngine 从 coding-flow/SKILL.md 加载。")
                    lines.append("每步操作完成后必须验证检查点，通过后才能进入下一步。")
                    return "\n".join(lines)
            except Exception:
                pass
    return None


def build_flow_instruction(
    flow_name: str,
    workspace_path: str = "",
    *,
    on_inject: "Callable[[str], None] | None" = None,
) -> str:
    """Return the agent instruction text for a flow template name.

    流程指令的唯一事实源是 SKILL.md（ProcessEngine 单文件嵌入方案）：
    - 所有流程型技能（含 -flow 后缀）都自带 SKILL.md + PROCESS_STEPS 块
    - 历史遗留的 _FLOW_INSTRUCTIONS 硬编码已删除（2026-08-29 命名统一后全部转正）
    - 找不到 SKILL.md → 返回空指令（由调用方兜底，不再回退硬编码）

    workspace_path: 工作目录根路径（如 $SHEPHERD_WORKSPACE）。
    对 coding-flow 等流程，会将 Step 输出中的相对路径替换为绝对路径，
    确保 context 压缩后路径不丢失。

    on_inject: **隐式加载埋点回调**（可选）。仅当流程正文**真的从 SKILL.md 读入**
    时调用一次 ``on_inject(flow_name)`` —— 「扫到候选」「列进选择清单」都不算。
    默认 ``None`` ⇒ 纯函数、零副作用（单测不必担心写盘）。
    """
    # 尝试从 SKILL.md 加载完整流程步骤（workspace_path 已嵌入 Step 输出）
    from_skill = _load_flow_from_skill_md(flow_name, workspace_path)
    if from_skill and on_inject is not None:
        try:
            on_inject(flow_name)
        except Exception:
            pass  # 埋点是附加数据，绝不阻断流程注入

    # 构建 cd 指令（token 高效：终端 cd 到 workspace，后续用相对路径）
    cd_prefix = ""
    if flow_name in ("coding-flow",) and workspace_path:
        cd_prefix = (
            f"【工作目录】\n"
            f"开始前先执行: cd {workspace_path}\n"
            f"所有 terminal 命令在此目录下执行。write_file 使用 Step 输出中的绝对路径。\n\n"
        )

    # 代码地图注入（护栏一 · 写码哲学护栏）：
    # coding-flow 触发时把 inventory compact 摘要随流程指令一起注入，模型写码时
    # 模块地图就在眼前（可见性由系统保证，不靠模型自觉去 cat）。对源码实时现算，
    # 无过时窗口；注入失败静默降级，绝不阻断流程。
    inventory_block = ""
    if flow_name == "coding-flow":
        inventory_block = _load_inventory_compact_summary()

    return cd_prefix + inventory_block + (from_skill or "")


def _load_inventory_compact_summary() -> str:
    """加载代码地图 compact 摘要（模块名 → 一行职责），供 coding-flow 注入。

    惰性导入 gen_inventory 避免模块加载期循环依赖；任何异常（源码缺失、
    扫描失败）返回空串——注入是增强，不是流程前提。
    """
    try:
        from shepherd.tools.gen_inventory import build_compact_summary

        summary = build_compact_summary()
        return f"\n{summary}\n" if summary else ""
    except Exception:
        return ""


# ── 领域清单指令 · Domain checklist instruction ─────────────
# 从规则选中的清单注入增强区


def _load_checklist_skill_md(skill_name: str) -> str | None:
    """从技能目录加载清单技能 SKILL.md 全文（含 frontmatter 解析后的正文）。

    搜索顺序：用户级技能目录（$SHEPHERD_HOME/skills）→ 框架内置技能目录
    与 _load_flow_from_skill_md 的搜索路径保持一致。
    """
    skill_dirs = [
        get_user_skills_dir(),
        get_skills_dir(),
    ]
    for base in skill_dirs:
        skill_path = os.path.join(base, skill_name, "SKILL.md")
        if os.path.isfile(skill_path):
            try:
                with open(skill_path, "r") as f:
                    return f.read()
            except Exception:
                return None
    return None


def _normalize_host_profiles(raw: Any) -> list[str]:
    """frontmatter ``host_profile`` 归一：标量/数组 → 去空小写列表（保序、去重）。

    **未声明（空）= 通用清单** —— 该清单不参与环境选单，输出与引入 host 前逐字符相同。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        h = str(item).strip().lower()
        if h and h not in out:
            out.append(h)
    return out


def build_checklist_instruction(
    skill_name: str,
    note: str = "",
    companion_flow: str = "bug-fix-flow",
    *,
    host: str = "",
    on_inject: "Callable[[str], None] | None" = None,
) -> str:
    """构建领域清单指令文本（从规则选中的清单注入增强区）。

    从 SKILL.md 加载清单正文，附上 frontmatter 的 companion_flow 声明说明。
    如果技能文件不存在（如内容尚未就绪），返回降级提示而不抛异常。

    **环境画像（host）**：清单 frontmatter 的 ``host_profile``（可选）声明该清单
    适用的环境；``host`` 为调用方（业务线装配）选定的环境画像。

    - **无 ``host_profile`` 的清单 = 通用清单** ⇒ 无视 ``host``，输出与引入本参数前**逐字符
      相同**（老技能零改动）。
    - 声明了 ``host_profile`` 的清单 ⇒ 头部带 ``host=<host>``，并渲染适用环境与归属业务线；
      ``host`` 不在声明内时附一致性告警（可见层一致性，同 companion_flow 校验）。

    Args:
        skill_name: 清单技能名（如 backend-debug-checklist）。
        note: 从规则的多领域词说明（可选）。
        companion_flow: 期望的配套流程名（校验 frontmatter 一致性）。
        host: 选定的环境画像（业务线装配给出；空 = 未判定）。
        on_inject: **隐式加载埋点回调**（可选）。仅当清单正文**真的从 SKILL.md
            读入**时调用 ``on_inject(skill_name)``；技能缺失走降级文案 ⇒ 不调用
            （降级文案不是「加载了技能」）。默认 ``None`` ⇒ 零副作用。

    Returns:
        格式化指令文本；技能缺失时返回带警告的降级文本。
    """
    md = _load_checklist_skill_md(skill_name)
    if not md:
        return (
            f"【领域排查清单：{skill_name}】⚠️ 技能文件未找到，"
            f"请按 bug-fix-flow 通用步骤排查，并请用户确认问题领域。"
        )

    if on_inject is not None:
        try:
            on_inject(skill_name)
        except Exception:
            pass  # 埋点是附加数据，绝不阻断清单注入

    # 解析 frontmatter 获取 description + companion_flow 声明 + 归属/环境画像
    fm_desc = ""
    fm_flow = ""
    fm_owner = ""
    host_profiles: list[str] = []
    body = md
    if md.startswith("---"):
        parts = md.split("---", 2)
        if len(parts) >= 3:
            try:
                import yaml
                fm = yaml.safe_load(parts[1].strip()) or {}
                fm_desc = str(fm.get("description", "")).strip()
                fm_flow = str(fm.get("companion_flow", "")).strip()
                # 归属业务线（新字段）：清单归属已升级为业务线；companion_flow 保留兼容读。
                fm_owner = str(fm.get("owner_business_line", "")).strip()
                # 环境画像（可选）：**无此声明 = 通用清单** ⇒ 与引入 host 前逐字符相同。
                host_profiles = _normalize_host_profiles(fm.get("host_profile"))
                body = parts[2].strip()
            except Exception:
                body = md

    # 校验 companion_flow 声明与期望一致（声明可见层一致性）
    flow_check = ""
    if fm_flow and fm_flow != companion_flow:
        flow_check = (
            f"\n⚠️ frontmatter 声明 companion_flow={fm_flow} 与规则期望 "
            f"{companion_flow} 不一致，请核对技能配置。"
        )

    # 环境画像渲染：只有**声明了 host_profile** 的清单才参与（通用清单零改动）。
    want_host = (host or "").strip().lower()
    host_suffix = f" · host={want_host}" if (host_profiles and want_host) else ""
    host_lines = ""
    if host_profiles:
        host_lines += f"\n> 🖥️ 适用环境 host_profile：{'、'.join(host_profiles)}"
        if want_host and want_host not in host_profiles:
            host_lines += (
                f"\n⚠️ 当前 host={want_host} 不在本清单声明的 host_profile "
                f"{host_profiles} 内，请核对清单选配。"
            )
    if fm_owner:
        host_lines += f"\n> 🏷️ 归属业务线 owner_business_line：{fm_owner}"

    desc_line = f"\n> {fm_desc}" if fm_desc else ""
    note_line = f"\n> 📌 {note}" if note else ""

    return (
        f"【领域排查清单：{skill_name} · Domain checklist{host_suffix}】{desc_line}"
        f"{note_line}\n"
        f"> 配合 {companion_flow} 使用：骨架步骤见流程模板，本清单提供该领域专属要点，"
        f"每步操作对照下列清单逐项检查（可勾选）。{flow_check}{host_lines}\n\n"
        f"{body}"
    )
