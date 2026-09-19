"""FlowScanner — skills 目录扫描器（L1/L2 frontmatter → flow 规则 + 技能关键词索引）。

L1 triggers 自声明 + L2 技能关键词索引规格：

一次遍历产出三样东西：
1. **flow 规则**：从 process 型技能 SKILL.md 的 ``process_contract.triggers``
   自声明解析（patterns / priority / domains / auto_story），新增 Flow 不再改核心代码。
2. **技能关键词索引**（Skill Graph 轻量索引的数据源，供索引落盘）：
   ``metadata.keywords`` 或回退 description 分词 → ``{技能名: [keywords]}``。
3. **usage 初始化种子**（不在此处写盘——由调用方按需调用 UsageTracker.ensure_entries，
   保持本模块纯解析、无副作用，方便单测）。

层级语义：调用方传入的技能目录按「高优先级在前」排列（如 L3 → L2 → L1 builtin →
L1 主目录），同名技能只取最先遇到的层（高层覆盖低层，与 SkillLoader 一致）。

校验：非法正则 / 非法 priority / 同技能重复 trigger id → error（该规则降级不触发，
不阻塞其他 flow）；跨技能同 priority 高度重叠 pattern → warning。与
triggers 自声明规格对齐。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


# ── 数据模型 ──────────────────────────────────────────────────────

@dataclass
class ScannedTrigger:
    """一个来自 frontmatter 的 trigger 组（扫描产物，尚未编译为正则）。

    Attributes:
        skill: 声明它的技能名（= flow 名，即 FlowRule.target）。
        trigger_id: trigger 组 id（默认 "main"）。
        patterns: 正则字符串数组（**强 pattern** —— 自带对象搭配的明确信号）。
        weak_patterns: **弱 pattern**（语境无关的孤立词/宽词，如「归档」「清理」「维护」）——
            命中只说明「消息提到了这件事」，**不说明「用户要求开工」**。引擎照样返回匹配
            （能力不丢），但把 ``FlowMatch.low_confidence`` 置真：调用方据此降级为
            「裸容器 + 反问」，绑定层（``flow.match_flows``）不据此自动绑定流程。
            归属由置信度闸门（动作指令闸门 + 确认闸门）统一裁决，而不是靠删 pattern。
        priority: 数值优先级（越大越先匹配；默认 10）。
        domains: 领域标签（小写英文，供 Skill Graph / 未来语义层）。
        auto_story: 唯一命中是否自动创建 Story（process_contract.auto_story，
            未声明默认 True —— 「新字段默认 true」）。
        description: 技能 description（供 selector 文本实时生成）。
        mask_terms: **专名遮蔽**词表（R1）—— 同目录 sibling 文件 ``proper-nouns.txt``
            的内容。引擎在跑 pattern 前先把这些专名整体遮蔽成等长占位符，避免专名
            内部的触发词造成误命中（「牧羊人智能体框架」里的「智能体」）。空 = 不遮蔽。
    """

    skill: str
    patterns: list[str] = field(default_factory=list)
    priority: int = 10
    domains: list[str] = field(default_factory=list)
    auto_story: bool = True
    trigger_id: str = "main"
    description: str = ""
    mask_terms: list[str] = field(default_factory=list)
    weak_patterns: list[str] = field(default_factory=list)


@dataclass
class ScanIssue:
    """扫描/校验发现的问题。"""

    level: str  # "error" | "warning"
    skill: str = ""
    message: str = ""

    def __str__(self) -> str:
        prefix = "🔴" if self.level == "error" else "🟡"
        return f"{prefix} [{self.skill}] {self.message}"


@dataclass
class FlowScanReport:
    """一次扫描的完整结果。

    Attributes:
        rules: 校验通过的 flow 触发声明（按优先级降序排列）。
        skill_keywords: 技能名 → 关键词（Skill Graph 轻量索引数据源）。
        skill_meta: 技能名 → 元数据（shepherd_category / 目录路径；索引落盘用）。
        issues: 校验问题（errors 已在 rules 中剔除对应声明）。
        scanned_skills: 实际扫到的技能名（去重后）。
    """

    rules: list[ScannedTrigger] = field(default_factory=list)
    skill_keywords: dict[str, list[str]] = field(default_factory=dict)
    skill_meta: dict[str, dict[str, str]] = field(default_factory=dict)
    issues: list[ScanIssue] = field(default_factory=list)
    scanned_skills: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[ScanIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[ScanIssue]:
        return [i for i in self.issues if i.level == "warning"]

    def ok(self) -> bool:
        """无 error（warning 不阻塞加载）。"""
        return not self.errors


# ── 专名遮蔽词表 · Proper-noun masking terms (R1) ──────────────────

# 词表文件（技能目录内，与 SKILL.md **同目录**）—— 可维护、非硬编码进正则。
PROPER_NOUN_FILE = "proper-nouns.txt"
# 词条最小长度：单字（如「羊」）遮蔽会把正常触发词一起吃掉 ⇒ 拒绝。
PROPER_NOUN_MIN_LEN = 2


def load_proper_nouns(skill_dir: Path) -> list[str]:
    """读取某技能目录下的专名白名单（``proper-nouns.txt``）。

    一行一个词；``#`` 开头为注释；空行忽略；短于 ``PROPER_NOUN_MIN_LEN`` 的条目跳过。
    文件不存在 / 读失败 ⇒ 空表（不遮蔽 —— fail-open 到引入本机制前的行为）。

    Returns:
        词表（按长度降序，长专名优先遮蔽）。
    """
    path = Path(skill_dir) / PROPER_NOUN_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return []
    terms: list[str] = []
    for line in raw.splitlines():
        term = line.strip()
        if not term or term.startswith("#") or len(term) < PROPER_NOUN_MIN_LEN:
            continue
        if term not in terms:
            terms.append(term)
    return sorted(terms, key=len, reverse=True)


# ── 校验器 ────────────────────────────────────────────────────────

# 兼容范围：spec 区间约定核心内置 90-100 / 一般 10-20 / 第三方 <10。
# 数值上允许 [0,100]；越界视为非法（防手误把 priority 写成 1000 级）。
PRIORITY_MIN = 0
PRIORITY_MAX = 100
PRIORITY_DEFAULT = 10


class TriggerValidator:
    """triggers 自声明 schema 校验。

    规则：
    1. pattern 必须可编译（非法正则 → error）
    2. priority 必须是 [0,100] 内整数（缺失 → 默认 10；非法 → error）
    3. 同一技能内 trigger id 重复 → error
    4. 跨技能同 priority + 相同原始 pattern → warning（高度重叠冲突）
    5. pattern 与内置护栏（legacy bug-fix 主规则原样词）完全重复 → warning
    6. weak_patterns 为可选字段：校验规则同 patterns，但非法项只剔除该条
       （弱信号不参与「明确请求」判定，出问题不该让强 pattern 一起降级）
    """

    def __init__(self, legacy_raw_patterns: list[str] | None = None) -> None:
        """legacy_raw_patterns: 既有内置规则原始正则（护栏重叠检测用）。"""
        self._legacy_raw = set(legacy_raw_patterns or [])

    def _compile_pattern_list(
        self,
        skill: str,
        trigger_id: str,
        key: str,
        raw: Any,
        issues: list[ScanIssue],
        *,
        required: bool = True,
    ) -> list[str]:
        """校验一组 pattern 字符串，返回合法项（非法项剔除并记 issue）。

        Args:
            key: frontmatter 字段名（``patterns`` / ``weak_patterns``），只影响报错文案。
            required: True 时非数组/空 → error；False（弱 pattern）时无声明即空表。
        """
        if raw is None:
            raw = []
        if not isinstance(raw, list):
            issues.append(ScanIssue(
                "error", skill,
                f"trigger '{trigger_id}' {key} 必须是数组 · {key} must be a list",
            ))
            return []
        if required and not raw:
            return []
        out: list[str] = []
        for j, pat in enumerate(raw):
            if not isinstance(pat, str) or not pat.strip():
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger '{trigger_id}' {key}[{j}] 非法 · pattern must be str",
                ))
                continue
            pat = pat.strip()
            try:
                re.compile(pat, re.IGNORECASE)
            except re.error as exc:
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger '{trigger_id}' {key} 非法正则 · invalid regex: {exc}",
                ))
                continue
            if pat in self._legacy_raw:
                issues.append(ScanIssue(
                    "warning", skill,
                    f"trigger '{trigger_id}' {key} pattern 与内置护栏规则原样重复 · "
                    "duplicates a legacy guardrail pattern",
                ))
            out.append(pat)
        return out

    def validate(
        self,
        skill: str,
        raw: dict[str, Any],
    ) -> tuple[list[ScannedTrigger], list[ScanIssue]]:
        """校验一个技能的 process_contract.triggers 声明块。

        Returns:
            (通过的触发声明, 校验问题)。非法项从声明中剔除（该 flow 降级不触发），
            不阻塞同技能其他合法 trigger 组。
        """
        triggers: list[ScannedTrigger] = []
        issues: list[ScanIssue] = []

        raw_triggers = raw.get("triggers", [])
        if not isinstance(raw_triggers, list) or not raw_triggers:
            return triggers, issues

        pc = raw  # process_contract 字典
        auto_story = pc.get("auto_story", True)
        if not isinstance(auto_story, bool):
            issues.append(ScanIssue(
                "error", skill,
                "process_contract.auto_story 必须是布尔值 · auto_story must be bool",
            ))
            auto_story = True

        seen_ids: set[str] = set()
        pattern_seen: set[str] = set()

        for i, group in enumerate(raw_triggers):
            if not isinstance(group, dict):
                issues.append(ScanIssue(
                    "error", skill,
                    f"triggers[{i}] 必须是映射 · trigger group must be a mapping",
                ))
                continue

            trigger_id = str(group.get("id") or f"auto-{i + 1}").strip()
            if trigger_id in seen_ids:
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger id 重复 '{trigger_id}' · duplicate trigger id",
                ))
                continue
            seen_ids.add(trigger_id)

            # ── priority ──
            priority = group.get("priority", PRIORITY_DEFAULT)
            if priority is None:
                priority = PRIORITY_DEFAULT
            if not isinstance(priority, int) or isinstance(priority, bool):
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger '{trigger_id}' priority 必须是整数 · priority must be int",
                ))
                continue
            if not (PRIORITY_MIN <= priority <= PRIORITY_MAX):
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger '{trigger_id}' priority={priority} 越界 "
                    f"[{PRIORITY_MIN},{PRIORITY_MAX}] · out of range",
                ))
                continue

            # ── patterns（强 pattern：自带对象搭配的明确信号）──
            raw_patterns = group.get("patterns", [])
            if not isinstance(raw_patterns, list) or not raw_patterns:
                issues.append(ScanIssue(
                    "error", skill,
                    f"trigger '{trigger_id}' 缺少 patterns（非空字符串数组）· missing patterns",
                ))
                continue

            compiled_ok = self._compile_pattern_list(
                skill, trigger_id, "patterns", raw_patterns, issues,
            )

            # ── weak_patterns（弱 pattern：语境无关的孤立词）──
            # 可选字段。命中只代表「消息提到了这件事」，不代表「用户要求开工」；
            # 引擎照样返回匹配（能力不丢），但打上 FlowMatch.low_confidence 标记，
            # 由置信度闸门决定「裸容器 + 反问」还是「完全不建」。
            # 弱 pattern 非法**只剔除该条**，不让整个 trigger 组降级。
            weak_ok = self._compile_pattern_list(
                skill, trigger_id, "weak_patterns",
                group.get("weak_patterns", []), issues, required=False,
            )

            if not compiled_ok:
                # 强 pattern 全部非法 ⇒ 该 trigger 组降级不触发（弱 pattern 不顶替：
                # 弱信号本就只代表「提到了」，撑不起一个流程的触发面）
                continue

            # 同技能内跨 trigger 组重复 pattern → warning
            for pat in compiled_ok + weak_ok:
                if pat in pattern_seen:
                    issues.append(ScanIssue(
                        "warning", skill,
                        f"pattern '{pat}' 在同技能多个 trigger 组重复 · repeated pattern",
                    ))
                pattern_seen.add(pat)

            domains_raw = group.get("domains", [])
            if not isinstance(domains_raw, list):
                issues.append(ScanIssue(
                    "warning", skill,
                    f"trigger '{trigger_id}' domains 必须是数组 · domains must be list",
                ))
                domains_raw = []

            triggers.append(ScannedTrigger(
                skill=skill,
                patterns=compiled_ok,
                priority=priority,
                domains=[str(d).strip().lower() for d in domains_raw if str(d).strip()],
                auto_story=auto_story,
                trigger_id=trigger_id,
                weak_patterns=weak_ok,
            ))

        return triggers, issues

    def detect_cross_skill_conflicts(
        self,
        rules: list[ScannedTrigger],
    ) -> list[ScanIssue]:
        """跨技能同 priority 完全重复 pattern → warning（冲突提示）。"""
        issues: list[ScanIssue] = []
        by_pattern: dict[str, list[ScannedTrigger]] = {}
        for r in rules:
            for pat in r.patterns:
                by_pattern.setdefault(pat, []).append(r)

        for pat, owners in by_pattern.items():
            if len(owners) < 2:
                continue
            prios = {o.priority for o in owners}
            if len(prios) != 1:
                continue
            names = sorted({o.skill for o in owners})
            issues.append(ScanIssue(
                "warning", owners[0].skill,
                f"同 priority={owners[0].priority} pattern '{pat}' 跨技能重复 "
                f"({', '.join(names)}) · same-priority pattern conflict",
            ))
        return issues


# ── 扫描器 ────────────────────────────────────────────────────────

class FlowScanner:
    """扫描技能目录，产出 flow 触发声明 + 技能关键词索引。

    Usage::

        scanner = FlowScanner(skill_dirs=[get_user_skills_dir(), get_skills_dir()])
        report = scanner.scan()
        # report.rules        → list[ScannedTrigger]（按 priority 降序）
        # report.skill_keywords → {name: [keywords]}
        # report.issues       → 校验问题
    """

    # description 分词回退的最小 token 数阈值
    _MIN_DESC_WORD = 2
    _DESC_STOP = frozenset({
        "the", "a", "an", "and", "or", "of", "to", "for", "with", "使用",
        "流程", "技能", "flow", "skill", "skills", "agent", "system",
        "when", "use", "used", "using", "how", "what", "for", "是", "的",
    })

    def __init__(self, skill_dirs: list[str], legacy_raw_patterns: list[str] | None = None) -> None:
        self._skill_dirs = [str(d) for d in skill_dirs]
        self._validator = TriggerValidator(legacy_raw_patterns=legacy_raw_patterns)

    # ── Public API ──────────────────────────────────────────

    def scan(self) -> FlowScanReport:
        """遍历全部技能目录（高层在前），解析 frontmatter，构建报告。"""
        report = FlowScanReport()
        seen_names: set[str] = set()
        all_rules: list[ScannedTrigger] = []
        by_skill: dict[str, dict[str, Any]] = {}

        for base in self._skill_dirs:
            root = Path(base)
            if not root.is_dir():
                continue
            for skill_md in sorted(root.rglob("SKILL.md")):
                name = skill_md.parent.name
                if name in seen_names:
                    continue  # 高层同名技能已收录（高层覆盖低层）
                seen_names.add(name)

                parsed = self._parse_skill(skill_md)
                if parsed is None:
                    continue
                fm, raw_text = parsed
                by_skill[name] = {"fm": fm, "path": skill_md}
                report.scanned_skills.append(name)
                report.skill_meta[name] = {
                    "category": str(fm.get("shepherd_category", "")).strip(),
                    "path": str(skill_md),
                }

                rules, issues = self._extract_flow_rules(name, fm)
                if rules:
                    # 专名遮蔽词表（与 SKILL.md 同目录的 sibling 文件）随规则一起产出
                    mask_terms = load_proper_nouns(skill_md.parent)
                    for r in rules:
                        r.mask_terms = list(mask_terms)
                all_rules.extend(rules)
                report.issues.extend(issues)

                report.skill_keywords[name] = self._extract_keywords(name, fm, raw_text)

        # 跨技能冲突检测
        report.issues.extend(self._validator.detect_cross_skill_conflicts(all_rules))

        # 排序：priority 降序（同 priority 保持扫描层序 = 稳定）
        all_rules.sort(key=lambda r: (-r.priority,))
        report.rules = all_rules
        return report

    # ── Internal ────────────────────────────────────────────

    def _extract_flow_rules(
        self,
        skill: str,
        fm: dict[str, Any],
    ) -> tuple[list[ScannedTrigger], list[ScanIssue]]:
        """从 frontmatter 提取 process 型技能的 triggers 声明。

        仅 process 型技能且声明了 ``process_contract.triggers`` 才产出 flow 规则；
        解析失败/缺字段 → 该技能不产出规则 + 告警（不阻塞其他技能）。
        """
        if fm.get("shepherd_category") != "process":
            return [], []

        pc = fm.get("process_contract", {})
        if not isinstance(pc, dict) or not pc.get("triggers"):
            return [], []

        # 声明了 triggers 但缺必要字段 → 告警不阻塞
        if "generates_flow" not in pc:
            return [], [ScanIssue(
                "warning", skill,
                "声明了 process_contract.triggers 但缺少 generates_flow · "
                "trigger without generates_flow",
            )]

        rules, issues = self._validator.validate(skill, pc)

        # 注入技能描述供 selector 使用
        desc = str(fm.get("description", "")).strip()
        for r in rules:
            r.description = desc

        return rules, issues

    def _extract_keywords(
        self,
        skill: str,
        fm: dict[str, Any],
        raw_text: str,
    ) -> list[str]:
        """技能关键词：metadata.keywords（显式）→ description 分词（回退）。

        首批供 Skill Graph 轻量索引（落盘 .skill-index.json）；不写 keywords 的
        技能回退用 description 分词。
        """
        meta = fm.get("metadata", {})
        if isinstance(meta, dict):
            kw = meta.get("keywords")
            if isinstance(kw, list):
                cleaned = [str(k).strip() for k in kw if str(k).strip()]
                if cleaned:
                    return cleaned

        desc = str(fm.get("description", "")).strip()
        # 优先中文/英文单词；过滤停用词与过短 token
        tokens: list[str] = []
        seen: set[str] = set()
        for m in re.finditer(r"[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z0-9-]{2,}", desc.lower()):
            tok = m.group()
            if tok in self._DESC_STOP or tok in seen:
                continue
            seen.add(tok)
            tokens.append(tok)
        return tokens[:12]

    @staticmethod
    def _parse_skill(path: Path) -> tuple[dict[str, Any], str] | None:
        """解析单个 SKILL.md 的 frontmatter + 原文。失败返回 None。"""
        try:
            raw = path.read_text(encoding="utf-8")
        except Exception:
            return None
        if not raw.startswith("---"):
            return None
        parts = raw.split("---", 2)
        if len(parts) < 3:
            return None
        try:
            fm = yaml.safe_load(parts[1].strip())
        except yaml.YAMLError:
            return None
        if not isinstance(fm, dict):
            return None
        name = str(fm.get("name", "")).strip()
        if not name or name != path.parent.name:
            return None
        return fm, raw
