"""Flow Enforcer — keyword scanner + rule engine for Phase 4-6 integration.

Scans inbound user messages for trigger patterns and returns matching
FlowRules.  The Gateway injects INJECT_SKILL results into the agent
context and instructs the agent to follow RUN_FLOW process templates
with checkpoint-verified tool calls.

Design: Phase 4-6 贯通 (kanban task t_xxxxxxxx)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Optional

from ..paths import get_skills_dir, get_user_skills_dir


class Action(Enum):
    """What to do when a rule matches."""
    RUN_FLOW = auto()       # Trigger a ProcessEngine template (checkpoint-verified)
    INJECT_SKILL = auto()   # Inject a skill reference into agent context


@dataclass
class DomainChecklistRule:
    """从规则 · Companion rule — 主规则命中后按领域词选择配套清单技能。

    主从规则链（design-bug-checklist-domains v1.1 §3.1/4.2）：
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
    """
    pattern: re.Pattern
    action: Action
    target: str
    description: str = ""
    companion_domains: list[DomainChecklistRule] = field(default_factory=list)

    @classmethod
    def from_raw(
        cls,
        raw_pattern: str,
        action: Action,
        target: str,
        description: str = "",
        companion_domains: Optional[list[DomainChecklistRule]] = None,
    ) -> "FlowRule":
        """Create a FlowRule from a raw regex string."""
        return cls(
            pattern=re.compile(raw_pattern, re.IGNORECASE),
            action=action,
            target=target,
            description=description or f"{action.name}: {target}",
            companion_domains=companion_domains or [],
        )


@dataclass
class FlowMatch:
    """Result of scanning text against rules.

    Attributes:
        rule: The matched FlowRule.
        matched_text: The substring that triggered the match.
        companion_skills: 主从规则链选中的清单技能名列表（主规则命中后由从规则
            领域词选择，最多一个 + 上下文注明可切换）。
        companion_note: 多领域词命中时的说明（告诉 Agent 已按优先级选用哪个、
            如需其他请说明）。
    """
    rule: FlowRule
    matched_text: str = ""
    companion_skills: list[str] = field(default_factory=list)
    companion_note: str = ""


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


# ── Rule definitions ──────────────────────────────────────

_RULES: list[FlowRule] = [
    # ── RUN_FLOW: 共享记忆写入 ──
    FlowRule.from_raw(
        r"写入共享|通知.*羊|告诉.*羊|共享给|写.*共享|记录到共享",
        Action.RUN_FLOW,
        "shared-memory-write-flow",
        "共享记忆写入流程 — 强制调用 write_signal 工具并 checkpoint 验证",
    ),
    # ── RUN_FLOW: 共享记忆读取 ──
    FlowRule.from_raw(
        r"共享层|从共享|感知.*共享|其他.*羊.*知道.*吗|查.*共享",
        Action.RUN_FLOW,
        "shared-memory-read-flow",
        "共享记忆读取流程 — 查询共享信号并汇报",
    ),
    # ── RUN_FLOW: 确认记忆 ──
    FlowRule.from_raw(
        r"确认.*记忆|记忆确认|锁定.*记忆|记住这个|这条.{0,3}记忆",
        Action.RUN_FLOW,
        "memory-confirm-flow",
        "记忆确认流程 — 晋升为长期记忆并锁定",
    ),
    # ── RUN_FLOW: 创建飞书文档 ──
    FlowRule.from_raw(
        r"创建.*文档|飞书.*文档|写.*飞书.*文档|发布.*文档|做.*飞书.*文档|lark-cli.*docs.*create",
        Action.RUN_FLOW,
        "create-feishu-doc-flow",
        "创建飞书云文档流程 — 5步：确认→预处理→创建→权限→汇报",
    ),
    # ── RUN_FLOW: 看板任务创建 ──
    FlowRule.from_raw(
        r"(?:创建|建|新建).*看板.*任务|kanban.*create.*task|分配.*任务.*看板|派发.*任务|看板任务",
        Action.RUN_FLOW,
        "kanban-create-task-flow",
        "流程化看板任务创建 — 4步：确认→构建body→创建→验证",
    ),
    # ── RUN_FLOW: 代码审查 ──
    FlowRule.from_raw(
        r"代码审查|code review|review.*代码|审查.*代码|检查.*代码.*质量",
        Action.RUN_FLOW,
        "code-review-flow",
        "代码审查流程 — 4步：设计一致性→接口契约→测试覆盖→合规检查",
    ),

    # ── INJECT_SKILL: shepherd-story / shepherd-flute ──
    FlowRule.from_raw(
        r"Story|story|需求单|需求|任务|待办|待办项|todo|TODO|执行项|事项|未完成|没完成|还没做|进行中|进度|项目|工程|清单|列表|查看.*任务|我的.*任务|还有什么|还要做",
        Action.INJECT_SKILL,
        "shepherd-story",
        "Story 操作指南 — 创建/查看/绑定/推进/完成",
    ),
    FlowRule.from_raw(
        r"牧笛|flute|上报|通知.*羊|告诉.*羊|跨智能体",
        Action.INJECT_SKILL,
        "shepherd-flute",
        "牧笛跨智能体通信 — 向其他智能体上报问题、分配任务",
    ),
    # ── Phase 2: Test Flow (独立测试验证) ──
    # 规则顺序 = 优先级：test-flow 必须在 coding-flow 之前，
    # 避免「帮我做测试」这类含「做/写」宽泛词的句子先命中 coding-flow
    FlowRule.from_raw(
        r"测试|验证|验收|回归测试|冒烟测试|QA|跑.*测试",
        Action.RUN_FLOW,
        "test-flow",
        "测试验证流程 — 只验证不修改，输出测试报告 (4步：对齐→用例→执行→报告)",
    ),
    # ── Phase 2: Bug Fix Flow (通用代码 bug 修复) ──
    # 规则顺序 = 优先级：bug-fix-flow 必须在 coding-flow 之前，
    # 否则「修复 bug」可能被 coding-flow 的宽泛词抢占
    # 主从规则链:
    #   主规则（本规则）触发骨架流程 + 补充「现象即排查」的领域现象词（500/白屏/报错等）
    #   从规则（companion_domains）只在主规则命中后按领域词选清单注入
    FlowRule.from_raw(
        rf"修复|修.*bug|bug.*修复|修一下|排查.*问题|排查.*bug|定位.*bug|解决.*bug|查.*bug|找.*bug|看.*bug|fix\b|debug\b|{_STATUS_CODE_500_PATTERN}|白屏|报错|崩溃|闪退|死锁|竞态|卡顿|超时|异常|故障|挂了|打不开|接口报错|接口异常|接口超时|脏数据|数据不一致",
        Action.RUN_FLOW,
        "bug-fix-flow",
        "通用代码 Bug 修复流程 — 复现→根因→修复→回归 (4步：复现→定位→修复→回归)，按领域清单逐项检查",
        companion_domains=_BUG_FIX_DOMAIN_RULES,
    ),
    # ── Phase 2: Ops Flow (运维/维护轻量流程) ──
    # 规则顺序 = 优先级：bug-fix-flow 之后、coding-flow 之前（维护类不与开发抢）
    # 触发场景补全 — 5 类：清理/掉线服务/告警日志/磁盘/例行维护
    # 修复「处理一下掉线问题」间隔词：处理.*掉线 而非连续 处理掉线
    # 边界约束：不加裸「检查」「查看」「日志」（太泛会误触发 coding 场景）
    # 巡检 从 architecture-review-flow 移除（ops 占用，避免双 RUN_FLOW 冲突）
    FlowRule.from_raw(
        (
            r"删除废弃|清理|批量删除|批量清理|清理.*残留|清理.*遗留|删除.*残留"
            r"|掉线|处理.*掉线|服务.*(状态|正常|异常)|网关.*(状态|掉线)|检查.*服务|进程.*状态|OOM|内存.*(不足|排查|检查)"
            r"|告警|监控.*异常|检查.*日志|查看.*日志|排查.*报错|错误日志"
            r"|磁盘|空间不足|清理.*磁盘|缓存.*清理"
            r"|例行维护|定期检查|巡检|维护|运维|ops\b|备份|归档"
        ),
        Action.RUN_FLOW,
        "ops-flow",
        "运维维护流程 — 准备→执行→汇报 (3步：对齐范围→逐个处理→汇总复盘)，比 coding-flow 轻量",
    ),
    # ── Phase 2: Create Flow (新增 Flow 的 Flow) ──
    # 规则顺序 = 优先级：coding-flow 之前（专属词「新建流程」避免与 coding 宽泛词撞车）
    FlowRule.from_raw(
        r"新建.*流程|新建.*flow|新流程|新.*flow|流程固化|固化.*流程|new.?flow|添加.*流程|注册.*流程|流程.*注册",
        Action.RUN_FLOW,
        "create-flow",
        "新增 Flow 的标准流程 — 6步：需求确认→模板生成→内容填充→自动校验→触发注册→测试交付",
    ),
    # ── Phase 2: Coding Flow (5-stage pipeline + 2 side paths) ──
    # plan/tdd/debug 已降级为 coding-flow 子步骤，保留在技能索引但不再独立触发
    # 规则顺序 = 优先级：coding-flow 必须在 prototype-flow 之前
    FlowRule.from_raw(
        r"设计|编写|写代码|开发|实现|做一个|写一个|写(?!\s*入\s*共享)|创建(?!\s*story|.*看板任务)|build|make|create(?!\s*story)|加.*功能|改.*模块|新增|重构",
        Action.RUN_FLOW,
        "coding-flow",
        "编程流程 — 5 阶段：对齐→规划→分解→TDD→交接",
    ),
    FlowRule.from_raw(
        r"原型|prototype|demo|试试看|能不能.*做|先看看",
        Action.RUN_FLOW,
        "prototype-flow",
        "快速原型 — 临时目录验证想法 (Side A)",
    ),
    FlowRule.from_raw(
        r"架构|代码质量|重构.*建议|improve",
        Action.RUN_FLOW,
        "architecture-review-flow",
        "架构巡检 — 只分析不修改，输出改进建议 (Side B)",
    ),
]


# ── Enforcer class ───────────────────────────────────────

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

    def __init__(self, rules: Optional[list[FlowRule]] = None):
        self._rules = rules or _RULES

    def scan(self, text: str) -> list[FlowMatch]:
        """Scan *text* against all rules.  Returns matches in rule-definition order.

        主从规则链：主规则（RUN_FLOW）命中后，若配置了 companion_domains，
        按领域词从从规则表选清单注入 FlowMatch.companion_skills。
        从规则只在主规则命中后评估——主规则未命中时从规则不注入（杜绝只来清单不跑流程）。
        """
        if not text:
            return []

        matches: list[FlowMatch] = []
        for rule in self._rules:
            m = rule.pattern.search(text)
            if m:
                match = FlowMatch(
                    rule=rule,
                    matched_text=m.group(0),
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
        """扫描文本并返回 (matches, manifests) — Phase 2 防幻觉。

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
        """Return the configured rule set (read-only)."""
        return list(self._rules)


# ── Flow instruction builder ─────────────────────────────

def _load_flow_from_skill_md(flow_name: str, workspace_path: str = "") -> str | None:
    """尝试从 SKILL.md 加载流程步骤，返回格式化的 Agent 指令。
    通过 ProcessEngine 的 parse_template_from_skill_md() 解析 HTML 注释
    中的 PROCESS_STEPS 块。如果技能文件存在且解析成功，返回结构化指令；
    否则返回 None，由调用方回退到硬编码指令。

    workspace_path: 若提供，会将 Step 输出中的相对路径（如 context/、prd/）
    替换为绝对路径（如 $SHEPHERD_WORKSPACE/context/），确保压缩后不丢失。
    """
    import os
    import re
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
                                    output_desc = re.sub(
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


def build_flow_instruction(flow_name: str, workspace_path: str = "") -> str:
    """Return the agent instruction text for a flow template name.

    流程指令的唯一事实源是 SKILL.md（ProcessEngine 单文件嵌入方案）：
    - 所有流程型技能（含 -flow 后缀）都自带 SKILL.md + PROCESS_STEPS 块
    - 历史遗留的 _FLOW_INSTRUCTIONS 硬编码已删除（2026-08-29 命名统一后全部转正）
    - 找不到 SKILL.md → 返回空指令（由调用方兜底，不再回退硬编码）

    workspace_path: 工作目录根路径（如 $SHEPHERD_WORKSPACE）。
    对 coding-flow 等流程，会将 Step 输出中的相对路径替换为绝对路径，
    确保 context 压缩后路径不丢失。
    """
    # 尝试从 SKILL.md 加载完整流程步骤（workspace_path 已嵌入 Step 输出）
    from_skill = _load_flow_from_skill_md(flow_name, workspace_path)

    # 构建 cd 指令（token 高效：终端 cd 到 workspace，后续用相对路径）
    cd_prefix = ""
    if flow_name in ("coding-flow",) and workspace_path:
        cd_prefix = (
            f"【工作目录】\n"
            f"开始前先执行: cd {workspace_path}\n"
            f"所有 terminal 命令在此目录下执行。write_file 使用 Step 输出中的绝对路径。\n\n"
        )

    # 代码地图注入（护栏一 · docs/design/coding-flow.md §3.1.4）：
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
    import os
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


def build_checklist_instruction(
    skill_name: str,
    note: str = "",
    companion_flow: str = "bug-fix-flow",
) -> str:
    """构建领域清单指令文本（从规则选中的清单注入增强区）。

    从 SKILL.md 加载清单正文，附上 frontmatter 的 companion_flow 声明说明。
    如果技能文件不存在（如内容尚未就绪），返回降级提示而不抛异常。

    Args:
        skill_name: 清单技能名（如 backend-debug-checklist）。
        note: 从规则的多领域词说明（可选）。
        companion_flow: 期望的配套流程名（校验 frontmatter 一致性）。

    Returns:
        格式化指令文本；技能缺失时返回带警告的降级文本。
    """
    import re

    md = _load_checklist_skill_md(skill_name)
    if not md:
        return (
            f"【领域排查清单：{skill_name}】⚠️ 技能文件未找到，"
            f"请按 bug-fix-flow 通用步骤排查，并请用户确认问题领域。"
        )

    # 解析 frontmatter 获取 description + companion_flow 声明
    fm_desc = ""
    fm_flow = ""
    body = md
    if md.startswith("---"):
        parts = md.split("---", 2)
        if len(parts) >= 3:
            try:
                import yaml
                fm = yaml.safe_load(parts[1].strip()) or {}
                fm_desc = str(fm.get("description", "")).strip()
                fm_flow = str(fm.get("companion_flow", "")).strip()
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

    desc_line = f"\n> {fm_desc}" if fm_desc else ""
    note_line = f"\n> 📌 {note}" if note else ""

    return (
        f"【领域排查清单：{skill_name} · Domain checklist】{desc_line}"
        f"{note_line}\n"
        f"> 配合 {companion_flow} 使用：骨架步骤见流程模板，本清单提供该领域专属要点，"
        f"每步操作对照下列清单逐项检查（可勾选）。{flow_check}\n\n"
        f"{body}"
    )
