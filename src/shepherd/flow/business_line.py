"""业务线（Business Line）— 实体层容器：定义、加载、装配解析与命中回执。

机制（一条骨架服务多环境，零流程复制）：

- **类型与实例分离**：业务线是**类型**（本模块），Story 是**实例**（``flow/db.py``）。
- **只持引用、不持正文**：正文永远在技能里（骨架流程技能 / 清单技能），业务线只登记
  「这条骨架在这些环境上要带哪些件」⇒ 不会出现第二份真相。
- **定义分层、与技能同构**：`L3 执行者专有 > L2 团队共享 > L1 引擎内置`（``paths``
  同一套路径出口），同名 key **整条覆盖**（不做字段级 merge）；「生效层」可查
  （:func:`definition_sources`），跨层覆盖留一行痕（:func:`trace_definition_override`）。
- **装配解析 = 纯查表**：``key × host → 装配单``。不含推理、不调模型；同一
  ``key + host`` 在任意时刻解析结果**逐字节一致**（判定性要求）。
- **引用闭合在装载时硬校验**（设计 §3.4）：``skeleton`` / ``checklists`` / ``capabilities``
  / ``knowledge`` 全是**技能名** —— 每个引用必须在**本层及更低层**真实存在，且低层定义
  **不得**上引高层技能（技能枚举复用 ``skills.loader``，不另立第二套判定）。
- **缺绑定显式报错**：key 未知 / host 未判定且无 ``default_host`` / host 不在
  ``host_profiles`` / host 已声明却无清单 ⇒ ``BusinessLineError``，**不静默退化**
  （静默退化会带着错的清单执行）。``host_profiles`` 为空（0.4.0 · #267）= 不按环境
  维度装配 ⇒ ``resolve()`` 不要求 host，直接返回骨架部分（``checklists`` 空）。
- **命中回执字段在此定死**：``BusinessLineHit`` 逐字段对齐
  [业务线设计](docs/design/business-line.md) §6.2 事件模型，是采集（批次 2）的**唯一字段来源**。
- **结局可填、默认留白**：``outcome`` 是 ``build_hit`` 的**可选**入参（默认
  :data:`OUTCOME_UNKNOWN`）—— 机械可观测信号可填，**没有信号就留白**；合法域
  :data:`OUTCOMES`，坏值显式报错。本模块**不生产**结局（谁有信号谁填）。

Design: docs/design/business-line.md（§三 定义 / §四 装配解析 / §五 命中 / §六 统计闭环）
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

# 定义落仓库：``<repo>/src/shepherd/flow/business_lines/*.yaml`` ——
# 可审阅、可 diff（设计 §三.2）。模块相对定位（同 migration_runner 的迁移目录先例），
# 不硬编码绝对路径；测试/多部署可用 ``dirs`` 覆盖。
DEFINITIONS_SUBDIR = "business_lines"
DEFINITION_SUFFIXES = (".yaml", ".yml")

# ── 分层（设计 §三.2「存储与版本」：与技能分层**同一套优先级**）──────────
# 高优先级在前；同名 key **整条覆盖**（不做字段级 merge，ADR 2026-10-12）。
# 标签与技能侧（``skills/loader.py::validate_skill_conflicts``）同一套词汇，
# 便于「技能 / 业务线」两份留痕并排对照。层数封顶 3 —— 层数本身就是漂移源。
LAYER_PROFILE = "L3-profile"   # 执行者专有 · $SHEPHERD_HOME/profiles/<id>/business_lines
LAYER_SHARED = "L2-shared"     # 团队共享 · $SHEPHERD_HOME/business_lines
LAYER_BUILTIN = "L1-builtin"   # 引擎内置 · <repo>/src/shepherd/flow/business_lines
_DEFINITION_LAYERS = (LAYER_PROFILE, LAYER_SHARED, LAYER_BUILTIN)

# 追踪档（设计 §三.1 ``tracking``）：full = 同时落结构、走校验；light = 注入即止、不开单。
TRACKING_FULL = "full"
TRACKING_LIGHT = "light"
TRACKING_VALUES = frozenset({TRACKING_FULL, TRACKING_LIGHT})

# key 形态：稳定标识、人类可读（如 ``ops-check``）。这是「讲到就能调出来」的把手。
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# 事件模型取值（设计 §6.2）：decision / outcome 的合法域。
DECISIONS = frozenset({"auto", "asked", "selected", "none"})
OUTCOMES = frozenset({"executed", "corrected", "abandoned", "unknown"})

#: 缺省结局 —— **没有结局信号**时的唯一取值（设计 §6.2 / §十）。
#: 「未知」不是「没问题」：读数方必须把它与真实结局分开（见
#: :mod:`shepherd.learning.business_line_analyzer` 的可测性判据）。
OUTCOME_UNKNOWN = "unknown"

#: **结局已知**的取值域 —— 读数侧「可测性」的唯一判据：结局已知的行数为 0 ⇒
#: 纠正率**不可测**（读数必须说「不可测」，不许展示 ``0``，设计 §6.4 / §6.6）。
KNOWN_OUTCOMES = frozenset(OUTCOMES - {OUTCOME_UNKNOWN})

#: **被否定**的结局（被纠正 / 被放弃）—— 误命中与纠正率的唯一取值来源（设计 §6.3 / §6.4）。
NEGATIVE_OUTCOMES = frozenset({"corrected", "abandoned"})

#: 漏命中的**路由原因**（issue #136）—— 只有 ``weak_signal`` 才是真的发出了反问。
#: ``""`` = 非漏命中决策（auto / 多命中 asked / selected），或没走到漏命中路由。
#: 只记枚举 token，绝不写入消息原文。
REASONS = frozenset(
    {
        "",
        "weak_signal",
        "not_weak_retrospective",
        "single_option",
        "existing_story",
        "flow_asking",
    }
)

# 候选置信：强触发词 = high；别名 = low（别名由统计生长，可靠性低于声明触发词）。
CONFIDENCE_HIGH = "high"
CONFIDENCE_LOW = "low"


class BusinessLineError(Exception):
    """业务线定义 / 装配错误 —— 显式失败，绝不静默退化（设计 §4.1）。"""


# ── 定义 ─────────────────────────────────────────────────────────


def _as_str_tuple(raw: Any) -> tuple[str, ...]:
    """把 YAML 标量/序列收敛成去空、去重的字符串元组（保序 = 确定性）。"""
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        s = str(item).strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def _normalize_host(value: str) -> str:
    """环境画像归一：去空白 + 小写（host 为 OS 级字符串，大小写不构成两维）。"""
    return (value or "").strip().lower()


@dataclass(frozen=True)
class BusinessLine:
    """一条业务线的定义（类型层）。

    Attributes:
        key: 稳定标识（如 ``ops-check``）。
        name: 显示名。
        skeleton: 骨架（流程技能名）。**一个业务线一条骨架，不复制**。
        host_profiles: 支持的环境画像（归一为小写）。**可为空** —— 空 = 不按环境维度
            装配（0.4.0 · #267）；此时 ``default_host`` 与 ``checklists`` 都必须为空。
        default_host: 环境画像无法判定时的兜底（必须 ∈ host_profiles，或为空）。
        checklists: 清单族 ``host → 清单技能名[]``（host 必须 ∈ host_profiles）。
        capabilities / knowledge: 本业务需要的能力技能 / 知识技能。
        tools: 所需工具（供权限与审批上下文判断）。
        tracking: ``full``（默认，落结构走校验）/ ``light``（注入即止，不开单）。
        track_level: 置信档（由统计推导，驱动确认强度；本批不产出统计）。
        triggers / aliases: 强触发词 / 别名（别名由统计生长）。
        negative: 否定词（命中即排除，治误命中）。
        priority: 优先级（沿用流程规则区间约定，[0,100]，越大越先）。
    """

    key: str
    name: str
    skeleton: str
    host_profiles: tuple[str, ...]
    default_host: str = ""
    checklists: dict[str, tuple[str, ...]] = field(default_factory=dict)
    capabilities: tuple[str, ...] = ()
    knowledge: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    tracking: str = TRACKING_FULL
    track_level: str = ""
    triggers: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    negative: tuple[str, ...] = ()
    priority: int = 10

    # ── 序列化 ──

    def to_dict(self) -> dict[str, Any]:
        """JSON 可序列化形态（实体表 ``definition_json`` 用；键序固定 ⇒ 可 diff）。"""
        return {
            "key": self.key,
            "name": self.name,
            "skeleton": self.skeleton,
            "host_profiles": list(self.host_profiles),
            "default_host": self.default_host,
            "checklists": {h: list(v) for h, v in self.checklists.items()},
            "capabilities": list(self.capabilities),
            "knowledge": list(self.knowledge),
            "tools": list(self.tools),
            "tracking": self.tracking,
            "track_level": self.track_level,
            "triggers": list(self.triggers),
            "aliases": list(self.aliases),
            "negative": list(self.negative),
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, source: str = "") -> "BusinessLine":
        """从定义字典构建；不合法 ⇒ ``BusinessLineError``（错误信息带根因与出处）。"""
        if not isinstance(raw, dict):
            raise BusinessLineError(f"业务线定义必须是映射 · definition must be a mapping{_at(source)}")

        def bad(msg: str) -> BusinessLineError:
            return BusinessLineError(f"{msg}{_at(source)}")

        key = str(raw.get("key", "")).strip()
        if not key:
            raise bad("缺少 key · missing key")
        if not _KEY_RE.match(key):
            raise bad(f"key 形态非法 '{key}'（须为小写字母/数字/连字符）· invalid key")

        name = str(raw.get("name", "")).strip()
        if not name:
            raise bad(f"'{key}': 缺少 name · missing name")

        skeleton = str(raw.get("skeleton", "")).strip()
        if not skeleton:
            raise bad(f"'{key}': 缺少 skeleton（骨架流程技能名）· missing skeleton")

        # 0.4.0 · #267：host_profiles **非必填** —— 空 = 不按环境维度装配（纯业务分类）。
        # 只认「没给 / 空列表」= 空，不认形态错误（数字 / 映射 ⇒ 显式报错，不静默当空）。
        raw_hosts = raw.get("host_profiles")
        if raw_hosts is not None and not isinstance(raw_hosts, (str, list, tuple)):
            raise bad(f"'{key}': host_profiles 必须是列表 · host_profiles must be a list")
        host_profiles = tuple(_normalize_host(h) for h in _as_str_tuple(raw_hosts))

        default_host = _normalize_host(str(raw.get("default_host", "") or ""))
        raw_checklists = raw.get("checklists") or {}
        if not isinstance(raw_checklists, dict):
            raise bad(f"'{key}': checklists 必须是映射 host → 清单名[] · must be a mapping")
        if not host_profiles:
            # 空语义：既无环境维度 ⇒ 既不能有兜底环境、也不能有清单族（否则二者悬空）。
            if default_host:
                raise bad(
                    f"'{key}': host_profiles 为空时 default_host 必须为空（收到 '{default_host}'）"
                    " · default_host must be empty when host_profiles is empty"
                )
            if raw_checklists:
                raise bad(
                    f"'{key}': host_profiles 为空时 checklists 必须为空（收到 {sorted(raw_checklists)}）"
                    " · checklists must be empty when host_profiles is empty"
                )
        if default_host and default_host not in host_profiles:
            raise bad(
                f"'{key}': default_host='{default_host}' 不在 host_profiles "
                f"{list(host_profiles)} · default_host not in host_profiles"
            )

        checklists: dict[str, tuple[str, ...]] = {}
        for host_raw, names_raw in raw_checklists.items():
            host = _normalize_host(str(host_raw))
            if not host:
                raise bad(f"'{key}': checklists 存在空 host 键 · empty host key")
            if host not in host_profiles:
                raise bad(
                    f"'{key}': checklists 绑定到未声明环境 '{host}'（host_profiles={list(host_profiles)}）"
                    " · checklist bound to undeclared host"
                )
            names = _as_str_tuple(names_raw)
            if not names:
                raise bad(f"'{key}': checklists['{host}'] 为空 · empty checklist list")
            checklists[host] = names

        tracking = str(raw.get("tracking", "") or TRACKING_FULL).strip().lower()
        if tracking not in TRACKING_VALUES:
            raise bad(
                f"'{key}': tracking='{tracking}' 非法（须为 {sorted(TRACKING_VALUES)}）· invalid tracking"
            )

        priority = raw.get("priority", 10)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise bad(f"'{key}': priority 必须是整数 · priority must be int")
        if not (0 <= priority <= 100):
            raise bad(f"'{key}': priority={priority} 越界 [0,100] · out of range")

        return cls(
            key=key,
            name=name,
            skeleton=skeleton,
            host_profiles=host_profiles,
            default_host=default_host,
            checklists=checklists,
            capabilities=_as_str_tuple(raw.get("capabilities")),
            knowledge=_as_str_tuple(raw.get("knowledge")),
            tools=_as_str_tuple(raw.get("tools")),
            tracking=tracking,
            track_level=str(raw.get("track_level", "") or "").strip(),
            triggers=_as_str_tuple(raw.get("triggers")),
            aliases=_as_str_tuple(raw.get("aliases")),
            negative=_as_str_tuple(raw.get("negative")),
            priority=priority,
        )


def _at(source: str) -> str:
    return f" · 出处 {source}" if source else ""


# ── 加载 ─────────────────────────────────────────────────────────


def default_definitions_dir() -> str:
    """定义目录缺省值（``L1 引擎内置``）：``<repo>/src/shepherd/flow/business_lines``。"""
    return str(Path(__file__).resolve().parent / DEFINITIONS_SUBDIR)


def _runtime_profile_id() -> str:
    """当前**运行身份**（``SHEPHERD_PROFILE``；未声明 ⇒ 框架默认实例名）。

    结构性场合（路径查找）走 ``security.roles`` 的**同一个出口** —— 不在本模块另立
    「默认 muyangren / 默认空串」的第二套口径（``roles.py`` 的单一读取点纪律）。
    延迟导入：``security`` 包 ``__init__`` 连带 approval / self_guard，模块级导入会给
    ``flow`` 添一条不必要且易成环的依赖（同 ``flow/story_owner`` 的修法）。
    """
    from ..security.roles import current_profile_id

    return current_profile_id()


def _layer_of(index: int, *, named: bool) -> str:
    """第 ``index`` 高位（0 起）的层标签。

    ``named`` 为真（缺省分层）⇒ 具名层（``L3-profile`` / ``L2-shared`` / ``L1-builtin``）；
    显式 ``dirs`` 传入的是**调用方自定的目录序列**，没有层名 ⇒ 如实记位次 ``#n``。
    """
    if named and index < len(_DEFINITION_LAYERS):
        return _DEFINITION_LAYERS[index]
    return f"#{index + 1}"


def definition_dirs(dirs: Optional[Iterable[str]] = None) -> list[str]:
    """返回定义目录列表（**高优先级在前**；同名 key 高层覆盖低层，与技能分层同构）。

    - ``dirs`` 显式传入 ⇒ **直接用传入值**（既有契约：测试与多部署不被分层默认值污染）
    - 缺省 ⇒ 分层解析：``L3 执行者专有`` / ``L2 团队共享`` 取自路径出口
      （``paths.resolve_business_line_dirs``，**不手拼路径**），``L1 引擎内置`` 仍是
      :func:`default_definitions_dir`（模块相对定位）

    目录可能不存在（L2 / L3 尚未创建）⇒ 调用方过滤（与 ``resolve_skill_dirs`` 同款）。
    """
    if dirs is not None:
        return [str(d) for d in dirs]
    from ..paths import resolve_business_line_dirs

    return [*resolve_business_line_dirs(_runtime_profile_id()), default_definitions_dir()]


def definition_layers(*, dirs: Optional[Iterable[str]] = None) -> list[tuple[str, str]]:
    """``(生效层标签, 目录)`` 列表，高优先级在前 —— 「生效层」与目录**同源**（设计 §三.2）。"""
    resolved = definition_dirs(dirs)
    named = dirs is None
    return [(_layer_of(i, named=named), base) for i, base in enumerate(resolved)]


@dataclass(frozen=True)
class DefinitionSource:
    """一条**生效**定义的出处 —— 「这个 key 生效的是哪一层」的答案（设计 §三.2）。

    分层最典型的坑是「我改了没生效」；有了它，改的是哪一层、被哪一层压住，一次查得。

    Attributes:
        key: 业务线 key。
        layer: 生效层标签（``L3-profile`` / ``L2-shared`` / ``L1-builtin``；显式 ``dirs`` ⇒ ``#n``）。
        path: 生效定义文件的物理路径。
    """

    key: str
    layer: str
    path: str

    def to_dict(self) -> dict[str, str]:
        return {"key": self.key, "layer": self.layer, "path": self.path}


def trace_definition_override(key: str, *, layer: str, overridden: str, path: Path | str) -> str:
    """跨层覆盖留痕（设计 §三.2 / §3.4 第 4 条「覆盖可见」）。

    Args:
        key: 业务线 key。
        layer: **生效层**（已收录的那一层）。
        overridden: **被覆盖的层**（本次跳过的低层）。
        path: **被覆盖**的那份定义文件路径。

    🔀 一行里三件事齐了：哪个 key、生效在哪层、压住了哪层 —— 「改了没生效」当场有答案。

    🔴 ``print`` 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，
    只靠 logger 的痕迹在生产（journald）看不见（团队约定同 ``gateway/learning_task``
    的 ``trace_review_outcome`` / ``trace_analysis_outcome``）。

    每次加载（每命中一次覆盖）都打，**不做去重**：覆盖是罕见事件，多一行可读的痕
    比多一份「打过没打过」的隐藏状态划算（状态越多越难解释）。

    Returns:
        实际打印的那一行（测试直接断言它，不必去抓 stdout）。
    """
    line = (
        f"🔀 [business-line] 业务线定义跨层覆盖 · definition override — key={key} "
        f"生效层={layer} 被覆盖层={overridden} 出处={path} "
        f"（同名 key 高层整条覆盖低层 · whole-entry override）"
    )
    print(line, flush=True)
    return line


def load_layered(
    *, dirs: Optional[Iterable[str]] = None
) -> tuple[dict[str, BusinessLine], dict[str, DefinitionSource]]:
    """一次扫描同时给出**生效定义集**与**每条的出处**（设计 §三.2）。

    顺序即优先级：第一个收录某 key 的层就是它的**生效层**；更高层再遇同名 key ⇒
    **整条覆盖**并留痕（不做字段级 merge —— 补丁式覆盖是漂移源，ADR 2026-10-12 已否决）；
    同层内按文件名排序（确定性）。

    单个文件解析失败 ⇒ ``BusinessLineError``（定义是**仓库内可审阅的资产**，坏定义必须
    响亮，不能像运行时扫描那样降级）—— 收录与否都先解析：被覆盖的那份同样是人的资产。

    扫描完成后做**引用闭合硬校验**（设计 §3.4）：引用的技能必须在**本层及更低层**真实
    存在，低层定义不得上引高层技能 ⇒ 不符即 ``BusinessLineError``（**不静默**，无跳过开关）。
    被覆盖的低层副本同样在册 —— 它会随框架发到别的部署上，一样要闭合。

    Returns:
        ``(key → BusinessLine, key → DefinitionSource)``。
    """
    found: dict[str, BusinessLine] = {}
    sources: dict[str, DefinitionSource] = {}
    parsed: list[tuple[BusinessLine, str]] = []
    for layer, base in definition_layers(dirs=dirs):
        root = Path(base)
        if not root.is_dir():
            continue  # L2 / L3 可能尚未创建
        for path in sorted(root.iterdir()):
            if path.suffix.lower() not in DEFINITION_SUFFIXES or not path.is_file():
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                raise BusinessLineError(f"业务线定义 YAML 解析失败 · invalid YAML: {exc} · 出处 {path}") from exc
            line = BusinessLine.from_dict(raw, source=str(path))
            parsed.append((line, layer))
            if line.key in found:
                trace_definition_override(
                    line.key,
                    layer=sources[line.key].layer,  # 生效层（已收录的高层）
                    overridden=layer,               # 被覆盖的层（本次跳过的低层）
                    path=path,                      # 被覆盖的那份文件
                )
                continue  # 高层已收录同名 key ⇒ 整条覆盖
            found[line.key] = line
            sources[line.key] = DefinitionSource(key=line.key, layer=layer, path=str(path))
    validate_reference_closure(parsed, skill_layers=_skill_layers())
    return found, sources


def load_all(*, dirs: Optional[Iterable[str]] = None) -> dict[str, BusinessLine]:
    """加载全部业务线定义：``key → BusinessLine``（``L3 > L2 > L1``，同名 key 高层覆盖低层）。"""
    return load_layered(dirs=dirs)[0]


def definition_sources(*, dirs: Optional[Iterable[str]] = None) -> dict[str, DefinitionSource]:
    """``key → 生效层出处``：回答「这个 key 生效的是哪一层 / 哪份文件」（设计 §三.2）。"""
    return load_layered(dirs=dirs)[1]


def load_definition(key: str, *, dirs: Optional[Iterable[str]] = None) -> BusinessLine:
    """按 key 加载单条定义；未定义 ⇒ ``BusinessLineError``（显式失败）。"""
    k = (key or "").strip()
    if not k:
        raise BusinessLineError("业务线 key 不能为空 · key must be non-empty")
    lines = load_all(dirs=dirs)
    if k not in lines:
        raise BusinessLineError(f"未定义的业务线 '{k}'（可用: {sorted(lines)}）· unknown business line")
    return lines[k]


def definitions_fingerprint(*, dirs: Optional[Iterable[str]] = None) -> str:
    """当前生效定义集的指纹（事件模型 ``rule_version`` 用：验证期比对改动前后窗口）。

    定义集规范化（键序固定）后取 sha256 前 16 位 ⇒ 同样的内容永远同样的值，
    内容一变值就变 ⇒ 「哪一版规则生效」可回溯（设计 §6.2 / §6.6）。
    """
    lines = load_all(dirs=dirs)
    payload = json.dumps(
        {k: v.to_dict() for k, v in sorted(lines.items())},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def definition_digest(line: BusinessLine) -> str:
    """**单条**定义的内容指纹（sha256 前 16 位）—— Issue 侧的组装快照/摘要（0.4.0 · #267）。

    与 :func:`definitions_fingerprint` **同一规范化口径**（同一 ``to_dict``、同一 JSON
    序列化参数）：同样内容永远同样值，内容一变（哪怕触发器 / 优先级 / host_profiles）
    值就变 ⇒ 审计能回答「这条 Issue 当初按哪一版业务线定义归的类」。

    🔴 只在**绑定那一刻**算一次并落库（``issues.business_line_digest``）；读侧**绝不现算**
    —— 定义事后被改，老 Issue 的快照不变（「不追溯控制已有 Issue」）。
    """
    payload = json.dumps(
        {line.key: line.to_dict()},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ── 引用闭合（装载时硬校验 · 设计 §3.4）──────────────────────────
#
# 业务线是**「引用的集合」** —— ``skeleton`` / ``checklists`` / ``capabilities`` /
# ``knowledge`` 全是**技能名**。技能分三层 ⇒ 一条定义能落在哪一层，是它引用技能集合的
# 函数；于是「共享业务线只用共享技能」是**校验的必然结果**，而不是靠自觉：
#
#   L3 定义 → 可用 ``L3 ∪ L2 ∪ L1`` 技能；L2 → ``L2 ∪ L1``；**L1 → 只能 ``L1``**
#
# ``tools`` **不在引用集内**：它是**工具名**（框架 / 插件工具），不是技能名、也不分层
# —— ``ops-check`` 的 ``[terminal, read_file, search_files]`` 即是反证；工具的存在性由
# 工具注册表在**调用期**裁决（本模块不做第二套工具枚举）。

#: 层位次（越小越高层）—— 定义侧与技能侧**同一套词汇**：``L3-profile`` < ``L2-shared`` <
#: ``L1-builtin``；技能侧的 ``L1-engine``（引擎主目录）与 ``L1-builtin`` 同属 L1。
#: 按 ``L<n>`` 前缀取位次 ⇒ 不必在本模块另抄一份技能侧标签表（标签由技能侧带回）。
_LAYER_TAG_RANKS = {"L3": 0, "L2": 1, "L1": 2}


def _layer_rank(label: str) -> Optional[int]:
    """层标签 → 位次；非层标签（显式 ``dirs=`` 的位次 ``#n``）⇒ ``None``（无层可分）。"""
    return _LAYER_TAG_RANKS.get(str(label or "").split("-", 1)[0])


def _layer_label_of(rank: int) -> str:
    """位次 → **定义侧**层标签（错误文案里说「该把定义放哪层」用）。"""
    return _DEFINITION_LAYERS[rank]


def _skill_references(line: BusinessLine) -> list[tuple[str, str]]:
    """定义引用的技能 ``(字段, 技能名)`` —— 骨架 / 清单 / 能力 / 知识（保序 ⇒ 确定性）。"""
    refs: list[tuple[str, str]] = [("skeleton", line.skeleton)]
    for host in sorted(line.checklists):
        for name in line.checklists[host]:
            refs.append((f"checklists[{host}]", name))
    for field_name, names in (("capabilities", line.capabilities), ("knowledge", line.knowledge)):
        for name in names:
            refs.append((field_name, name))
    return refs


def validate_reference_closure(
    parsed: Iterable[tuple[BusinessLine, str]],
    *,
    skill_layers: list[tuple[str, frozenset[str]]],
) -> None:
    """装载时**引用闭合**硬校验（设计 §3.4 第 1 / 2 条）—— 悬空引用**响亮**，不静默。

    判据（一条定义 = 一条引用集合）：

    1. **引用存在** —— 引用的技能必须在**本层及更低层**真实存在
    2. **不跨层上引** —— 低层定义不得引用高层技能（否则内置定义跑到没有该技能的部署上就悬空）

    「本层及更低层」按层位次判定。显式 ``dirs=`` 传入的序列**没有层名**（位次 ``#n``）
    ⇒ 只做**存在性**校验：无层可分时如实不做跨层判定，不假装有层。

    Args:
        parsed: ``(定义, 该定义的层标签)`` 序列 —— 含**被覆盖**的低层副本（它们同样是人
            的资产，会随框架发到别的部署上）。
        skill_layers: 技能侧分层技能名（``skills.loader.skill_names_by_layer``，高优先级在前）。

    Raises:
        BusinessLineError: 首条不符定义的全部问题**一次列出**（key / 字段 / 技能名 / 期望层 / 改法）。
    """
    for line, layer in parsed:
        problems: list[str] = []
        def_rank = _layer_rank(layer)
        for field_name, name in _skill_references(line):
            ranks = [
                r
                for r in (_layer_rank(label) for label, names in skill_layers if name in names)
                if r is not None
            ]
            if not ranks:
                problems.append(
                    f"  · 字段 {field_name} 引用不存在的技能 '{name}' ⇒ 装配期会拿着指向空气的"
                    f"装配单执行 · dangling reference（改法：修正引用，或先创建技能 '{name}'）"
                )
                continue
            if def_rank is not None and max(ranks) < def_rank:
                home = _layer_label_of(min(ranks))
                problems.append(
                    f"  · 字段 {field_name} 引用高层技能 '{name}'（只存在于 {home}）⇒ 本定义装到"
                    f"没有该技能的部署上会悬空 · upward reference across layers"
                    f"（改法：把定义下沉到 {home}，或改用本层及更低层的技能）"
                )
        if problems:
            raise BusinessLineError(
                f"业务线 '{line.key}'（层 {layer}）引用未闭合 · unclosed skill reference\n"
                + "\n".join(problems)
            )


def _skill_layers() -> list[tuple[str, frozenset[str]]]:
    """当前部署的技能分层清单（``skills.loader`` 单一实现；延迟导入避免 import 环）。"""
    from ..skills.loader import skill_names_by_layer

    return skill_names_by_layer(_runtime_profile_id())


# ── 装配解析（key × host → 装配单）────────────────────────────────


@dataclass(frozen=True)
class Assembly:
    """装配单：一次查表的确定结果（设计 §4.1 输出）。

    ``checklists`` 为**本环境**的清单技能名（其余 host 的清单不出现 ⇒ 两套环境共用同一骨架）。
    """

    key: str
    name: str
    host: str
    skeleton: str
    checklists: tuple[str, ...]
    capabilities: tuple[str, ...]
    knowledge: tuple[str, ...]
    tools: tuple[str, ...]
    tracking: str
    track_level: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "host": self.host,
            "skeleton": self.skeleton,
            "checklists": list(self.checklists),
            "capabilities": list(self.capabilities),
            "knowledge": list(self.knowledge),
            "tools": list(self.tools),
            "tracking": self.tracking,
            "track_level": self.track_level,
        }


def resolve(
    key: str,
    host: str = "",
    *,
    definition: Optional[BusinessLine] = None,
    dirs: Optional[Iterable[str]] = None,
) -> Assembly:
    """``key × host → 装配单``（纯查表，无推理、无模型调用）。

    0.4.0 · #267：``host_profiles`` 为空（不按环境维度装配）⇒ **不要求 host**，直接返回
    骨架部分（``host=""`` / ``checklists=()``）—— 定义不带环境维度，就没有「未判定」可言。

    host 缺省（空）⇒ 取 ``default_host``；仍无 ⇒ 显式报错。host 不在 ``host_profiles``
    ⇒ 显式报错（**不静默退化**到某套清单 —— 退化的代价是带着错的清单执行）。host 已声明
    却**没配清单** ⇒ 显式报错（设计 §3.4 第 3 条「环境画像完整」—— 补掉曾经的静默空清单）。

    Args:
        key: 业务线 key。
        host: 环境画像（大小写与空白归一后比较）。
        definition: 已加载的定义（省一次 IO）；缺省按 ``key`` 加载。
        dirs: 定义目录覆盖（测试/多部署）。

    Returns:
        装配单 ``Assembly``。

    Raises:
        BusinessLineError: key 未知 / host 无法判定 / host 不受支持 / 该 host 未配清单。
    """
    line = definition if definition is not None else load_definition(key, dirs=dirs)
    if not line.host_profiles:
        # 无环境维度 ⇒ 骨架 + 业务件照装，清单为空（host 原样留空，不伪造一个环境）。
        return Assembly(
            key=line.key,
            name=line.name,
            host="",
            skeleton=line.skeleton,
            checklists=(),
            capabilities=line.capabilities,
            knowledge=line.knowledge,
            tools=line.tools,
            tracking=line.tracking,
            track_level=line.track_level,
        )
    h = _normalize_host(host)
    if not h:
        h = line.default_host
    if not h:
        raise BusinessLineError(
            f"业务线 '{line.key}': 环境画像未判定且未声明 default_host ⇒ 无法装配"
            " · host undetermined and no default_host"
        )
    if h not in line.host_profiles:
        raise BusinessLineError(
            f"业务线 '{line.key}': 不支持环境 '{h}'（host_profiles={list(line.host_profiles)}）"
            " · unsupported host"
        )
    checklists = line.checklists.get(h)
    if not checklists:
        # 声明在 host_profiles 里的 host 必须配清单（设计 §3.4 第 3 条）——
        # 曾经的 ``.get(h, ())`` 会**静默**给出一张空清单，代价是「带着空清单执行」。
        raise BusinessLineError(
            f"业务线 '{line.key}': 环境 '{h}' 已声明（host_profiles）但未配清单 ⇒ 装配单会带着"
            f"空清单执行 · host declared without checklists\n"
            f"  改法：在该定义的 checklists 下补 "
            f"``{h}: [<清单技能名>]``（或把 '{h}' 从 host_profiles 移除）"
        )
    return Assembly(
        key=line.key,
        name=line.name,
        host=h,
        skeleton=line.skeleton,
        checklists=checklists,
        capabilities=line.capabilities,
        knowledge=line.knowledge,
        tools=line.tools,
        tracking=line.tracking,
        track_level=line.track_level,
    )


# ── 命中与回执（事件模型 · 设计 §6.2）─────────────────────────────


@dataclass(frozen=True)
class Candidate:
    """候选集的一项：``{line, matched_by, span, confidence}``（设计 §6.2）。

    Attributes:
        line: 候选业务线 key。
        matched_by: **依据哪个词** —— 原文里真正命中的那个词面（不是模式本身）。
        span: 命中区间 ``(start, end)``（原文坐标）。
        confidence: ``high``（强触发词）/ ``low``（别名）。
    """

    line: str
    matched_by: str
    span: tuple[int, int]
    confidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "matched_by": self.matched_by,
            "span": [self.span[0], self.span[1]],
            "confidence": self.confidence,
        }


@dataclass
class BusinessLineHit:
    """一条消息的业务线命中事件 —— **批次 2 采集的唯一字段来源**（本批定死）。

    逐字段对齐 [业务线设计](docs/design/business-line.md) §6.2 事件模型：

    - ``ts`` / ``profile`` / ``chat_id``：时间、执行者、会话
    - ``msg``：**消息原文**（语义保留 —— 挖掘别名候选必须知道用户原话）
    - ``host``：环境画像
    - ``candidates``：**候选集（含落选）** —— ``{line, matched_by, span, confidence}``
    - ``decision``：``auto`` / ``asked`` / ``selected`` / ``none``
    - ``chosen`` / ``rejected``：最终归属 / 落选项
    - ``outcome``：``executed`` / ``corrected`` / ``abandoned`` / ``unknown``
    - ``rule_version``：当时生效的业务线定义版本（验证期比对用）
    - ``reason``：漏命中路由原因（``REASONS`` 枚举；默认 ``""``，只记 token 不记原文）
    """

    ts: str = ""
    profile: str = ""
    chat_id: str = ""
    msg: str = ""
    host: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    decision: str = "none"
    chosen: str = ""
    rejected: list[str] = field(default_factory=list)
    outcome: str = OUTCOME_UNKNOWN
    rule_version: str = ""
    reason: str = ""

    def candidate_dicts(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self.candidates]

    def to_dict(self) -> dict[str, Any]:
        """append-only JSONL 的一行（键序固定 ⇒ 可直接 diff）。"""
        return {
            "ts": self.ts,
            "profile": self.profile,
            "chat_id": self.chat_id,
            "msg": self.msg,
            "host": self.host,
            "candidates": self.candidate_dicts(),
            "decision": self.decision,
            "chosen": self.chosen,
            "rejected": list(self.rejected),
            "outcome": self.outcome,
            "rule_version": self.rule_version,
            "reason": self.reason,
        }


def _first_literal(text: str, terms: Iterable[str]) -> Optional[re.Match[str]]:
    """按给定顺序找**第一个**在文中出现的词（字面量、忽略大小写），返回正则命中。

    字面量而非正则：业务线匹配的对象是**业务名**（如「运维检查」），比动作短语更概括；
    正则留给流程触发层（设计 §5.1 两层的分工）。
    """
    for term in terms:
        m = re.search(re.escape(term), text, re.IGNORECASE)
        if m:
            return m
    return None


def match_candidates(
    text: str,
    host: str = "",
    *,
    definitions: Optional[dict[str, BusinessLine]] = None,
    dirs: Optional[Iterable[str]] = None,
) -> list[Candidate]:
    """扫描文本 → 候选集（纯查表：字面触发词 + 别名 + 否定词 + 环境画像）。

    判据（设计 §5.4 / §5.5）：

    - ``negative`` 命中 ⇒ **整条排除**（治误命中）
    - 『环境本身就是消歧维度』：给了 host 时，只保留支持该 host 的业务线；
      ``host_profiles`` 为空（0.4.0 · #267）= 不按环境维度装配 ⇒ 任何 host 下都参与
    - 强触发词优先于别名（同一条线取先命中的那一类）；同类取先出现的词

    Returns:
        候选列表，按 ``priority`` 降序、同优先级按 key 升序（**确定性**）。
    """
    text = text or ""
    if not text.strip():
        return []
    lines = definitions if definitions is not None else load_all(dirs=dirs)
    h = _normalize_host(host)

    candidates: list[Candidate] = []
    ordered = sorted(lines.values(), key=lambda ln: (-ln.priority, ln.key))
    for line in ordered:
        if h and line.host_profiles and h not in line.host_profiles:
            continue  # 环境画像不匹配 ⇒ 不是候选（环境本身即消歧维度；空 host_profiles = 与环境无关）
        if _first_literal(text, line.negative):
            continue  # 否定词命中 ⇒ 排除
        m = _first_literal(text, line.triggers)
        confidence = CONFIDENCE_HIGH
        if m is None:
            m = _first_literal(text, line.aliases)
            confidence = CONFIDENCE_LOW
        if m is None:
            continue
        candidates.append(
            Candidate(
                line=line.key,
                matched_by=text[m.start():m.end()],
                span=(m.start(), m.end()),
                confidence=confidence,
            )
        )
    return candidates


def build_hit(
    text: str,
    host: str = "",
    *,
    definitions: Optional[dict[str, BusinessLine]] = None,
    dirs: Optional[Iterable[str]] = None,
    profile: str = "",
    chat_id: str = "",
    ts: str = "",
    outcome: str = OUTCOME_UNKNOWN,
) -> BusinessLineHit:
    """构建一次消息的业务线命中事件（回执字段与采集字段同源，见 §6.2）。

    decision 判定：候选 0 条 ⇒ ``none``；1 条 ⇒ ``auto``；多条 ⇒ ``asked``
    （多命中**不出装配单**，列候选反问用户 —— 设计 §5.2）。

    ``rule_version`` 取当前定义集指纹（``definitions_fingerprint``）。

    ``outcome``（结局）是**可选**入参，默认 :data:`OUTCOME_UNKNOWN`（向后兼容 ——
    不传时逐字段与改动前相同）：

    - 只有拿到**机械可观测**的结局信号（闸门决策 / 显式否定）才允许填。**没有信号就是
      ``unknown``**：靠猜（读自然语言「像不像在纠正」）把留白换成一个看起来像结论的取值，
      是把「读数的假 0」换成「语料的假数据」，**更坏**（设计 §十）。
    - 本函数只负责「结局**能被填上**」——判定行为（decision / chosen / candidates）
      一字不改，键集也一字不增。
    - 取值必须落在 :data:`OUTCOMES` 内，否则显式 :class:`BusinessLineError`
      （坏值不静默落盘）。
    """
    if outcome not in OUTCOMES:
        raise BusinessLineError(
            f"结局取值非法: '{outcome}'（合法域 {sorted(OUTCOMES)}）"
            f" · illegal outcome\n"
            f"  结局只能由机械可观测信号填；没有信号就留 '{OUTCOME_UNKNOWN}'，不要猜"
        )
    lines = definitions if definitions is not None else load_all(dirs=dirs)
    candidates = match_candidates(text, host, definitions=lines)
    hit = BusinessLineHit(
        ts=ts,
        profile=profile,
        chat_id=chat_id,
        msg=text or "",
        host=_normalize_host(host),
        candidates=[c.to_dict() for c in candidates],
        outcome=outcome,
        rule_version=_fingerprint_of(lines),
    )
    if not candidates:
        hit.decision = "none"
    elif len(candidates) == 1:
        hit.decision = "auto"
        hit.chosen = candidates[0].line
    else:
        hit.decision = "asked"
    return hit


def _fingerprint_of(definitions: dict[str, BusinessLine]) -> str:
    """给定定义集的内容指纹（与 :func:`definitions_fingerprint` 同构）。"""
    payload = json.dumps(
        {k: v.to_dict() for k, v in sorted(definitions.items())},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
