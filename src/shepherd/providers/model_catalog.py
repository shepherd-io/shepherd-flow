"""模型预设定单 —— 按提供商分组的公开模型目录（与模型适配同源）。

Design: docs/design/configuration.md —— 安装器 §7.1（候选菜单 / 两级选项 / 名单维护方式）

定位 · Why this file exists
    框架内**模型名只有这一处真源**。安装器的模型候选菜单、文档与诊断都从这里取，
    谁也不许再抄一份（``scripts/install.sh`` 里零模型名 —— 只「问框架」）。
    落点与 :mod:`shepherd.providers.provider_dialect` 同包：**名单**与**适配**
    是同一类知识（「这个模型该怎么调」与「有哪些模型可调」），放一起才不会漂。

分层 · Layering（与技能三层、业务线三层同构）
    内置目录（:data:`CATALOG`，本文件）  <  实例声明（``config``）

    实例声明的三个来源（与安装器既有候选来源逐条对齐）：

      1. ``providers.<名>.models``      → 追到该提供商分组
      2. ``model.fallback``（列表）     → 追到 ``model.provider`` 分组
      3. ``model.default``（单个）      → 同上

    **实例只做追加，不删内置**；同名（同分组内同 id）去重，**内置优先**
    （内置带 ``label`` 与出处注释）。

默认项优先级 · Default resolution（唯一真源在这一层，安装器不猜）
    全局：``cfg["model"]["default"]``（若落在候选里） > 无（``""``）
    分组：该组候选里的 ``model.default`` > 该组内置的 ``recommended`` > 无
    ``default_source`` 标注来源（``"model.default"`` / ``"catalog"``），
    供菜单标注「这是谁的偏好」—— 与「你自己手输的」区分开。

可持续完善 · How to maintain（名单**必然腐坏**，所以给出维护方式）
    1. **加一条模型** = 在 :data:`CATALOG` 里对应提供商的 ``models`` 元组里加一个
       :class:`ModelEntry`；**加一个提供商** = 加一个 :class:`ProviderEntry`。
    2. 只放**有公开端点的公开供应商**（Azure / 自建中转这类只能手输，不进名单）。
    3. 每条都写两样：``label``（人看的名字）与 ``note``（一句话定位：档位 / 方言 /
       限制），并在**上方注释**里写「出处 + 核验日期」。
       ⚠️ 出处信息放注释、**不做加载期硬校验** —— 名单可以慢慢补，缺出处就报错
       会把「来补名单的人」卡住；静默出无出处的推荐才是要防的（所以注释是**义务**，
       只是不用机器强制）。
    4. 每个提供商**至多一条** ``recommended=True``（该组默认）；多条 ⇒
       :class:`CatalogError`（「默认是谁」不唯一，菜单就不可复现）。这是**结构**
       不变量，不是出处校验 —— 与 :class:`~shepherd.providers.provider_dialect.DialectError`
       同一类「违反即早响」。
    5. 模型下线 / 改名 ⇒ **只改本文件**。改完跑 ``pytest tests/test_model_catalog.py``。
    6. 名字拿不准 ⇒ **宁缺勿滥**：菜单里永远留「手动输入」这条出口，凑数写没核过的
       名字比空着危险（腐坏目录看起来像「官方推荐」，会被放心地选错）。
    7. 名字 / 注释里**不许**出现：内部实例名、内网端点、本机绝对路径、裸编号引用
       （开源仓红线，见 ``scripts/prepush-redline-check.sh``）。

调用约定 · Callers
    :func:`load_catalog` 是唯一读取入口（纯函数，输入是**已加载的配置 dict**，
    不自己碰文件系统）；:func:`main` 是给安装器内联 python 用的最小入口
    （``--lines`` = 菜单用的行协议，:func:`render_lines`；``--json`` = 排查用的纯数据）。
    ``providers`` 包是**惰性再导出**（PEP 562）⇒ 读名单**不需要**适配器依赖，裸解释器
    也能跑到；但任何真的要调模型适配器的路径仍在**装了依赖的解释器**（venv）下跑。
    「调不到 ≠ 没有」—— 失败必须显式说明原因（见 :func:`main`）。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Iterable

# ══════════════════════════════════════════════════════════════════════
# 数据模型 —— 内置名单的声明侧
# ══════════════════════════════════════════════════════════════════════


class CatalogError(ValueError):
    """内置名单**结构**不合法 · Malformed built-in catalog.

    在**加载期**抛出（:func:`validate_catalog`），不发任何请求：重复 id、
    空 id、一个分组多条 ``recommended`` 都是本地就能判定的结构错误。
    **不出处缺失而报错** —— 那只纪在注释里（见模块 docstring 第 3 条）。
    """


@dataclass(frozen=True)
class ModelEntry:
    """内置名单里的一条模型 · One model in the built-in catalog.

    Attributes:
        id: 模型名（**落进配置的就是它** · 唯一真源）。
        label: 人看的名字；空 ⇒ 展示时退回 ``id``。
        recommended: 是否该提供商的默认项（每组至多一条）。
        note: 一句话定位（档位 / 方言 / 限制）；出处与核验日期写在**上方注释**。
        context_window: 上下文窗口（token）。``None`` = **未核验** ⇒ 调用方走兜底并
            一次性告警（设计 §2.3：宁可「不知道」，不要「编一个数」）。
        source: 窗口数据出处（一句话，人看的）。
        verified_at: 核验日期 ``YYYY-MM-DD``（不为空即「这条数被人核过」）。
    """

    id: str
    label: str = ""
    recommended: bool = False
    note: str = ""
    context_window: int | None = None
    source: str = ""
    verified_at: str = ""

    def display_label(self) -> str:
        """展示用名字（空则退回 id）· Label for humans."""
        return self.label or self.id


@dataclass(frozen=True)
class ProviderEntry:
    """内置名单里的一个提供商分组 · One provider group.

    Attributes:
        id: 提供商标识（与 ``config.yaml`` 的 ``providers`` 键同名，可被实例追加）。
        label: 分组标题（菜单第一级显示的就是它）。
        hint: 一句话说明（端点风格 / 方言 / 怎么用）。
        models: 该提供商下的候选模型。
    """

    id: str
    label: str = ""
    hint: str = ""
    models: tuple[ModelEntry, ...] = ()

    def display_label(self) -> str:
        """展示用名字（空则退回 id）· Label for humans."""
        return self.label or self.id


# ══════════════════════════════════════════════════════════════════════
# 内置名单 —— 只放「有公开端点的公开供应商」
#
# 每条出处的写法：`出处：…（核验：YYYY-MM-DD）`。核验日期到期了就复核一次，
# 改不动的名字宁可删掉（菜单里永远有「手动输入」）。
# ══════════════════════════════════════════════════════════════════════

#: 窗口数据的出处标注 · Provenance label for the token-budget numbers below.
#: 一次核验、逐条复用：出处写进 ``source``，日期写进 ``verified_at``（不靠注释漂移）。
WINDOW_SOURCE_VENDOR = "厂商公开文档（上下文窗口上限）"
WINDOW_VERIFIED_AT = "2026-12-02"

CATALOG: tuple[ProviderEntry, ...] = (
    # 出处：厂商公开文档 + 本仓 models 探测（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="deepseek",
        label="DeepSeek",
        hint="官方端点 · Anthropic 与 OpenAI 兼容双通道",
        models=(
            ModelEntry(
                id="deepseek-flash",
                label="DeepSeek Flash",
                recommended=True,
                note="快速档 · 日常问答与工具调用",
                context_window=1_000_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
            ModelEntry(
                id="deepseek-v4-pro",
                label="DeepSeek V4 Pro",
                note="推理档 · 复杂任务，单次调用更贵",
                context_window=1_000_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
            ModelEntry(
                id="deepseek-chat",
                label="DeepSeek Chat",
                note="经典兼容名 · OpenAI 兼容端点",
                context_window=1_000_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="moonshot",
        label="Moonshot / Kimi",
        hint="api.moonshot.cn · OpenAI 兼容",
        models=(
            ModelEntry(
                id="kimi-k2",
                label="Kimi K2",
                recommended=True,
                note="长上下文 · OpenAI 兼容端点",
                context_window=262_144,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="qwen",
        label="阿里云百炼 / Qwen",
        hint="dashscope.aliyuncs.com · OpenAI 兼容模式",
        models=(
            ModelEntry(
                id="qwen-max",
                label="Qwen Max",
                recommended=True,
                note="旗舰档 · 兼容模式端点",
                context_window=131_072,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）
    # ⚠️ 方舟的推理接入点 ID（形如 ep-…）与模型名不同名 ⇒ 那类用「手动输入」。
    # ⚠️ 窗口**未核验** ⇒ 留空，走兜底 + 一次性告警（不编数字，见模块 docstring 第 6 条）。
    ProviderEntry(
        id="doubao",
        label="火山方舟 / 豆包",
        hint="ark.cn-beijing.volces.com · OpenAI 兼容",
        models=(
            ModelEntry(
                id="doubao-seed-1.6",
                label="Doubao Seed 1.6",
                recommended=True,
                note="通用档 · 推理接入点 ID 请手输；窗口未核验",
            ),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="openai",
        label="OpenAI",
        hint="api.openai.com · 新模型族用 max_completion_tokens",
        models=(
            ModelEntry(
                id="gpt-5",
                label="GPT-5",
                recommended=True,
                note="新模型族 · 输出预算参数名不同（见 provider_dialect）",
                context_window=400_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
            ModelEntry(
                id="gpt-5-mini",
                label="GPT-5 mini",
                note="轻量档",
                context_window=400_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
            # 窗口未核验 ⇒ 留空（走兜底 + 一次性告警）
            ModelEntry(id="o3-mini", label="o3-mini", note="推理档；窗口未核验"),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="anthropic",
        label="Anthropic",
        hint="api.anthropic.com · Messages 协议",
        models=(
            ModelEntry(
                id="claude-sonnet-4",
                label="Claude Sonnet 4",
                recommended=True,
                note="平衡档 · 工具调用可靠",
                context_window=200_000,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
        ),
    ),
    # 出处：厂商公开文档（核验：2026-10-15）；窗口核验 2026-12-02
    ProviderEntry(
        id="google",
        label="Google Gemini",
        hint="generativelanguage.googleapis.com · OpenAI 兼容端点",
        models=(
            ModelEntry(
                id="gemini-2.5-pro",
                label="Gemini 2.5 Pro",
                recommended=True,
                note="原生方言预算在 generationConfig.maxOutputTokens",
                context_window=1_048_576,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
            ModelEntry(
                id="gemini-2.5-flash",
                label="Gemini 2.5 Flash",
                note="快速档",
                context_window=1_048_576,
                source=WINDOW_SOURCE_VENDOR,
                verified_at=WINDOW_VERIFIED_AT,
            ),
        ),
    ),
)


# ══════════════════════════════════════════════════════════════════════
# 族表 —— 名单之外的模型按「**最长键前缀**」猜窗口
# ══════════════════════════════════════════════════════════════════════
#
# 为什么要有它（设计 §2.3 的解析顺序第 ③ 步）：名单**必然补不全**，但
# `deepseek-v4-flash-0731` 这种名单外的新版本号仍属同一族 —— 它的窗口通常与族一致。
# 只认前缀、**取最长匹配**：`gpt-5-mini` 必须先命中 `gpt-5-mini` 而不是 `gpt-5`。
# 🔴 命中族表也要如实标记来源（``family``），不要伪装成「厂商核验过的精确值」。

MODEL_FAMILY_WINDOWS: tuple[tuple[str, int], ...] = (
    ("deepseek", 1_000_000),
    ("gpt-5", 400_000),
    ("gemini-2.5", 1_048_576),
    ("claude", 200_000),
    ("kimi-k2", 262_144),
    ("qwen-max", 131_072),
)


def catalog_window(model: str) -> tuple[int, str, str] | None:
    """按模型名查**名单内**窗口 · Window from the built-in catalog, if any.

    Returns:
        ``(context_window, source, verified_at)``；模型不在名单里、或窗口未核验 ⇒ ``None``。
    """
    wanted = (model or "").strip()
    if not wanted:
        return None
    for provider in CATALOG:
        for entry in provider.models:
            if entry.id == wanted and entry.context_window:
                return (
                    int(entry.context_window),
                    entry.source or "内置名单",
                    entry.verified_at,
                )
    return None


def family_window(model: str) -> tuple[int, str] | None:
    """按**最长前缀**在族表里猜窗口 · Longest-prefix family guess.

    Returns:
        ``(context_window, "family:<命中的键>")``；没有命中 ⇒ ``None``。
    """
    wanted = (model or "").strip().lower()
    if not wanted:
        return None
    best: tuple[str, int] | None = None
    for prefix, window in MODEL_FAMILY_WINDOWS:
        if wanted.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, window)
    if best is None:
        return None
    return int(best[1]), f"family:{best[0]}"


# ══════════════════════════════════════════════════════════════════════
# 数据模型 —— 合并后的读取侧（直接驱动菜单）
# ══════════════════════════════════════════════════════════════════════

#: 候选来源：框架内置目录 · came from the built-in catalog.
ORIGIN_CATALOG = "catalog"

#: 候选来源：实例配置声明 · declared by the instance config.
ORIGIN_INSTANCE = "instance"

#: 默认项来源：实例的 ``model.default`` · the instance's own preference.
SOURCE_INSTANCE_DEFAULT = "model.default"

#: 默认项来源：名单里该组的 ``recommended`` · the catalog's recommendation.
SOURCE_CATALOG = "catalog"

#: 兜底分组：实例声明了模型却没标提供商（id 为空串，label 给人看）。
UNGROUPED_ID = ""
UNGROUPED_LABEL = "实例声明（未标注提供商）"


@dataclass(frozen=True)
class CatalogModel:
    """合并后的一个候选模型 · One merged candidate.

    Attributes:
        id: 落进配置的模型名。
        label: 展示名（来自内置名单；实例追加的退回 ``id``）。
        recommended: 是否该组内置默认。
        note: 内置名单里的一句话定位（实例追加的为空）。
        origin: ``"catalog"`` / ``"instance"``（菜单标注来源用）。
    """

    id: str
    label: str
    recommended: bool = False
    note: str = ""
    origin: str = ORIGIN_CATALOG


@dataclass(frozen=True)
class CatalogGroup:
    """合并后的一个提供商分组 · One merged provider group.

    Attributes:
        id: 提供商标识（``""`` ⇒ 兜底分组「实例声明」）。
        label: 分组标题。
        hint: 一句话说明。
        models: 该组候选（内置在前、实例追加在后，已去重）。
        default: 该组默认项（``""`` ⇒ 该组无默认）。
        default_source: 默认项来源（``model.default`` / ``catalog`` / ``""``）。
    """

    id: str
    label: str
    hint: str = ""
    models: tuple[CatalogModel, ...] = ()
    default: str = ""
    default_source: str = ""

    def model_ids(self) -> list[str]:
        """该组候选的模型名（顺序即菜单顺序）· Model ids in menu order."""
        return [m.id for m in self.models]

    def find(self, model_id: str) -> CatalogModel | None:
        """按模型名找候选（找不到 ⇒ ``None``）· Look up one candidate."""
        for m in self.models:
            if m.id == model_id:
                return m
        return None


@dataclass(frozen=True)
class Catalog:
    """合并后的完整名单 · The merged catalog (ready to drive a menu).

    Attributes:
        groups: 分组列表（内置顺序在前，实例新组按 id 排序在后）。
        default: 全局默认模型名（``""`` ⇒ 无 —— 调用方**不要**自己编一个）。
        default_source: 全局默认的来源（同上两个取值）。
        default_provider: 全局默认所在的分组 id（``""`` ⇒ 无）。
    """

    groups: tuple[CatalogGroup, ...] = ()
    default: str = ""
    default_source: str = ""
    default_provider: str = ""

    # ---- 面向菜单的视图 -------------------------------------------------

    def is_empty(self) -> bool:
        """是否一个候选都没有 · No candidate at all."""
        return not any(g.models for g in self.groups)

    def as_map(self) -> dict[str, list[tuple[str, str, bool]]]:
        """``{分组 id → [(模型 id, 展示名, 是否默认)]}`` · Grouped view.

        验收口径就是它：**分组结构可读**。空组也保留（分组本身是信息）。
        """
        return {
            g.id: [(m.id, m.label, m.id == g.default) for m in g.models]
            for g in self.groups
        }

    def provider_menu_default(self) -> tuple[str, str]:
        """**一级菜单**（提供商）的默认项 ⇒ ``(提供商 id, 来源)``；没有 ⇒ ``("", "")``。

        与 :attr:`default_provider` **不是一回事**：那个说的是「全局默认**模型**落在哪个
        分组」，这个说的是「**提供商这一级菜单**预选谁」—— 前者没有时后者仍可能给得出：

          1. 有全局默认（``model.default`` 落在候选里）⇒ 就是它所在的分组，来源
             :data:`SOURCE_INSTANCE_DEFAULT`
          2. 否则**第一个有默认项的组**（没有 ``model.default`` 时，组默认项都来自名单的
             ``recommended``）⇒ 来源取该组的 ``default_source``
          3. 否则 ``("", "")`` —— **不替调用方猜**（那一级菜单就没有默认项）

        为什么要有第 2 条：菜单里「回车即用默认」是给「全回车装完」用的。只认
        ``model.default`` 会让首装（实例还没写 ``model.default``）的提供商一级**没有
        默认项** —— 等于逼用户至少选一次，而名单里本来就有明确的第一推荐（best-first）。
        来源一并给出，菜单才能标出「这是**谁的**偏好」，与「你自己手输的」区分开。
        """
        if self.default:
            return self.default_provider, self.default_source
        for group in self.groups:
            if group.default:
                return group.id, group.default_source
        return "", ""

    def to_dict(self) -> dict[str, Any]:
        """给 ``--json`` / 安装器用的纯数据视图 · JSON-friendly payload."""
        pmenu_default, pmenu_source = self.provider_menu_default()
        return {
            "default": self.default,
            "default_provider": self.default_provider,
            "default_source": self.default_source,
            "provider_menu_default": pmenu_default,
            "provider_menu_default_source": pmenu_source,
            "empty": self.is_empty(),
            "providers": [
                {
                    "id": g.id,
                    "label": g.label,
                    "hint": g.hint,
                    "default": g.default,
                    "default_source": g.default_source,
                    "models": [
                        {
                            "id": m.id,
                            "label": m.label,
                            "recommended": m.recommended,
                            "note": m.note,
                            "origin": m.origin,
                            "is_default": m.id == g.default,
                        }
                        for m in g.models
                    ],
                }
                for g in self.groups
            ],
        }


# ══════════════════════════════════════════════════════════════════════
# 结构校验 —— 「违反即早响」（只管结构，不查出处）
# ══════════════════════════════════════════════════════════════════════


def validate_catalog(catalog: Iterable[ProviderEntry] | None = None) -> None:
    """校验内置名单的**结构**不变量；违反抛 :class:`CatalogError`。

    查三样（都是「本地就能判定、判错会让菜单不可复现」的）：

    1. id 非空且不重复（提供商之间、同提供商内）
    2. 每个提供商的 ``recommended`` **至多一条**（组默认必须唯一）
    3. 不查出处 / 不查能否调到（见模块 docstring 第 3 条）

    Args:
        catalog: 待校验的名单；``None`` ⇒ 用当前的 :data:`CATALOG`
            （每次调用现读模块全局，便于测试与将来外置）。
    """
    if catalog is None:
        catalog = CATALOG
    seen_providers: set[str] = set()
    for provider in catalog:
        if not provider.id:
            raise CatalogError("提供商 id 不能为空（分组 id 是菜单第一级的取值）")
        if provider.id in seen_providers:
            raise CatalogError(f"提供商 id 重复：{provider.id} —— 同一 id 只能有一组")
        seen_providers.add(provider.id)

        seen_models: set[str] = set()
        recommended: list[str] = []
        for model in provider.models:
            if not model.id:
                raise CatalogError(f"提供商 {provider.id} 下有空的模型 id")
            if model.id in seen_models:
                raise CatalogError(
                    f"提供商 {provider.id} 下模型 id 重复：{model.id} —— 同名只能有一条"
                )
            seen_models.add(model.id)
            if model.recommended:
                recommended.append(model.id)
        if len(recommended) > 1:
            raise CatalogError(
                f"提供商 {provider.id} 有多条 recommended（{', '.join(recommended)}）："
                f"组默认必须唯一，请只留一条 —— 菜单的默认项要可复现"
            )


# ══════════════════════════════════════════════════════════════════════
# 实例侧解析 —— 一律「宽容读、不报错」
# ══════════════════════════════════════════════════════════════════════


def _as_str_list(value: Any) -> list[str]:
    """把配置里的「模型名列表」宽容地读成 list[str]。

    ``None`` / 缺键 ⇒ 空；裸字符串 ⇒ 单元素（不因为写法不同就丢掉候选）；
    非字符串元素（数字、dict）⇒ 跳过（**不报错**：坏配置不该让人装不了框架）。
    """
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[Any] = [value]
    elif isinstance(value, (set, frozenset)):
        items = sorted(value)          # 集合没有顺序 ⇒ 排序后再读（菜单顺序要可复现）
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _providers_block(cfg: dict[str, Any]) -> dict[str, Any]:
    """``cfg["providers"]``（形状不对 ⇒ ``{}``）· Providers block, defensively."""
    block = cfg.get("providers")
    return block if isinstance(block, dict) else {}


def _model_block(cfg: dict[str, Any]) -> dict[str, Any]:
    """``cfg["model"]``（形状不对 ⇒ ``{}``）· Model block, defensively."""
    block = cfg.get("model")
    return block if isinstance(block, dict) else {}


# ══════════════════════════════════════════════════════════════════════
# 唯一读取入口
# ══════════════════════════════════════════════════════════════════════


def load_catalog(instance_cfg: dict[str, Any] | None = None) -> Catalog:
    """合并「框架内置目录 ∪ 实例配置」⇒ 可直接驱动菜单的 :class:`Catalog`。

    Args:
        instance_cfg: 已加载的实例配置（通常是
            :func:`shepherd.config_loader.load_instance_config` 的返回）。
            ``None`` / 空 dict / 形状不对的块 ⇒ **纯内置目录，不报错**。

    Returns:
        分组名单 + 全局默认 + 每组默认（``""`` 表示「没有」—— 不替调用方编）。

    合并语义（与安装器既有候选来源逐条对齐）：

      - 内置在前、实例追加在后；同分组内同名去重（**内置优先**，保留 label 与出处）
      - ``providers.<名>.models`` → 该提供商分组（内置没这个提供商 ⇒ 新建分组，
        标题退回 id）
      - ``model.fallback`` / ``model.default`` → ``model.provider`` 指向的分组；
        该键缺省且分组里也没有同名候选 ⇒ 归入兜底分组
        :data:`UNGROUPED_LABEL`（``id == ""``）
      - 默认项：``model.default``（若落在候选里）> 该组 ``recommended`` > 无
    """
    validate_catalog()

    cfg: dict[str, Any] = instance_cfg if isinstance(instance_cfg, dict) else {}
    providers_cfg = _providers_block(cfg)
    model_cfg = _model_block(cfg)

    order: list[str] = []
    labels: dict[str, str] = {}
    hints: dict[str, str] = {}
    models: dict[str, list[CatalogModel]] = {}
    seen: dict[str, set[str]] = {}

    def ensure_group(provider_id: str, label: str = "", hint: str = "") -> None:
        if provider_id not in models:
            order.append(provider_id)
            models[provider_id] = []
            seen[provider_id] = set()
            labels[provider_id] = label or provider_id or UNGROUPED_LABEL
            hints[provider_id] = hint
            return
        # 后到的非空 label / hint 只用来补空缺，不覆盖已有（内置优先）
        if label and not labels.get(provider_id):
            labels[provider_id] = label
        if hint and not hints.get(provider_id):
            hints[provider_id] = hint

    def add_model(provider_id: str, model: CatalogModel) -> bool:
        """追加一个候选；已存在（同组同名）⇒ 返回 False，不覆盖。"""
        if model.id in seen[provider_id]:
            return False
        seen[provider_id].add(model.id)
        models[provider_id].append(model)
        return True

    # ── ① 内置目录（顺序即菜单顺序）──
    for provider in CATALOG:
        ensure_group(provider.id, provider.label, provider.hint)
        for model in provider.models:
            add_model(
                provider.id,
                CatalogModel(
                    id=model.id,
                    label=model.display_label(),
                    recommended=model.recommended,
                    note=model.note,
                    origin=ORIGIN_CATALOG,
                ),
            )

    # ── ② 实例：providers.<名>.models（按 id 排序，保证输出可复现）──
    for provider_id in sorted(providers_cfg):
        pdata = providers_cfg.get(provider_id)
        declared = _as_str_list(
            pdata.get("models") if isinstance(pdata, dict) else None
        )
        if not declared:
            continue
        ensure_group(str(provider_id))
        for model_id in declared:
            add_model(
                str(provider_id),
                CatalogModel(
                    id=model_id,
                    label=model_id,
                    origin=ORIGIN_INSTANCE,
                ),
            )

    # ── ③ 实例：model.fallback / model.default（归到 model.provider 名下）──
    home_provider = str(model_cfg.get("provider") or "").strip()
    loose: list[str] = _as_str_list(model_cfg.get("fallback"))
    instance_default = str(model_cfg.get("default") or "").strip()
    if instance_default:
        loose.append(instance_default)

    for model_id in loose:
        if any(model_id in seen.get(gid, ()) for gid in order):
            continue  # 已经在某个分组里 ⇒ 不重复追加（内置或 providers 声明过）
        target = home_provider
        if not target:
            target = UNGROUPED_ID
        ensure_group(
            target,
            label="" if target else UNGROUPED_LABEL,
        )
        add_model(
            target,
            CatalogModel(id=model_id, label=model_id, origin=ORIGIN_INSTANCE),
        )

    # ── ④ 默认项：全局 + 每组 ──
    all_ids = {m.id for gid in order for m in models[gid]}
    global_default = instance_default if instance_default in all_ids else ""
    global_source = SOURCE_INSTANCE_DEFAULT if global_default else ""
    default_provider = ""
    if global_default:
        for gid in order:
            if global_default in seen[gid]:
                default_provider = gid
                break

    groups: list[CatalogGroup] = []
    for gid in order:
        group_models = tuple(models[gid])
        listed = {m.id for m in group_models}
        if global_default and global_default in listed:
            group_default = global_default
            group_source = SOURCE_INSTANCE_DEFAULT
        else:
            group_default = ""
            group_source = ""
            for model in group_models:
                if model.recommended:
                    group_default = model.id
                    group_source = SOURCE_CATALOG
                    break
        groups.append(
            CatalogGroup(
                id=gid,
                label=labels.get(gid) or gid,
                hint=hints.get(gid, ""),
                models=group_models,
                default=group_default,
                default_source=group_source,
            )
        )

    return Catalog(
        groups=tuple(groups),
        default=global_default,
        default_source=global_source,
        default_provider=default_provider,
    )


# ══════════════════════════════════════════════════════════════════════
# 最小入口 —— 仅供安装器内联 python 调用（不是面向用户的命令行面）
# ══════════════════════════════════════════════════════════════════════

#: 退出码：拿到实例配置（或压根没指定）· Instance config read.
EXIT_OK = 0

#: 退出码：**调不到**实例配置（解释器缺依赖 / 配置读不出）。
#: stdout 仍给内置名单，stderr 说明原因 —— 「调不到 ≠ 没有」，不许静默降级。
EXIT_UNREADABLE = 2

# ══════════════════════════════════════════════════════════════════════
# 行协议 —— 安装器菜单的机器接口（制表符分隔 · 纯 shell 可读，不引 jq）
# ══════════════════════════════════════════════════════════════════════

#: 行协议版本：安装器按首行判读，**改协议必须改它**（不能悄悄变义）。
LINE_PROTOCOL_VERSION = "1"

#: ``status`` 取值：名单读到（内含纯内置名单 —— 「没有实例配置」不等于「调不到」）。
LINE_STATUS_OK = "ok"

#: ``status`` 取值：**调不到**（解释器缺依赖 / 配置读不出）⇒ 另带 ``reason`` 行。
LINE_STATUS_UNREADABLE = "unreadable"


def _cell(value: str) -> str:
    """协议单元格：制表符 / 换行会**撕碎行结构** ⇒ 压成空格（不静默丢内容）。"""
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _flag(value: bool) -> str:
    """布尔写成 ``0`` / ``1`` —— shell 里判空串比判 ``true`` / ``false`` 少一处漂移。"""
    return "1" if value else "0"


def render_lines(
    catalog: Catalog,
    *,
    status: str = LINE_STATUS_OK,
    reason: str = "",
) -> str:
    """把名单渲染成**行协议**（安装器菜单用）· Tab-separated view for the installer.

    每行以 ``kind`` 开头、制表符分隔；其余字段一律 **``键=值``**，空值 ⇒ **该键省略**::

        protocol                1
        status                  ok | unreadable
        reason                  <调不到的原因>              （仅 unreadable）
        empty                   0 | 1
        default                 model=<模型名> source=<来源>
        provider_menu_default   id=<提供商 id> source=<来源>
        group                   id=… label=… hint=… default=… default_source=…
        model                   group=… id=… label=… recommended=0|1 is_default=0|1 origin=…

    🔴 为什么**不用位置字段**：shell 的 ``read`` 一旦把制表符放进 ``IFS``，制表符就按
    **空白分隔符**处理（连续两个被吞成一个、行首行尾被忽略）⇒ 只要有一个字段为空
    （``hint`` 就常为空），后面每个字段**整体错位**（``default`` 跑到 ``hint`` 的位置）。
    键值对没有这个陷阱，也不怕日后插字段（改义必须动 :data:`LINE_PROTOCOL_VERSION`）。
    值里的制表符 / 换行由 :func:`_cell` 压成空格（否则会撕碎行结构）。

    ``status`` 由**调用方**给（:func:`main` 知道配置读没读到）：``unreadable`` 时附带
    ``reason`` —— 这正是「**调不到 ≠ 没有**」在协议层的落法：调用方拿 ``status`` 就能把
    「框架明确说没有」（``ok`` + ``empty 1`` / 没有 ``model`` 行）与「调不到」分开。

    空名单也给得出（``protocol`` + ``status`` + ``empty 1``，没有 ``group`` / ``model`` 行）。
    """

    def field(key: str, value: str) -> str:
        """一个 ``键=值`` 字段（空值 ⇒ 空串，交给 :func:`row` 丢掉）· One cell."""
        return "" if str(value) == "" else f"{key}={_cell(value)}"

    def row(kind: str, *cells: str) -> str:
        """组装一行协议：``kind`` + 各非空字段 · Assemble one protocol line."""
        return "\t".join([kind, *[c for c in cells if c]])

    pmenu_default, pmenu_source = catalog.provider_menu_default()
    lines: list[str] = [
        f"protocol\t{_cell(LINE_PROTOCOL_VERSION)}",
        f"status\t{_cell(status)}",
    ]
    if reason:
        lines.append(f"reason\t{_cell(reason)}")
    lines.append(f"empty\t{_flag(catalog.is_empty())}")
    lines.append(
        row(
            "default",
            field("model", catalog.default),
            field("source", catalog.default_source),
        )
    )
    lines.append(
        row(
            "provider_menu_default",
            field("id", pmenu_default),
            field("source", pmenu_source),
        )
    )
    for group in catalog.groups:
        lines.append(
            row(
                "group",
                field("id", group.id),
                field("label", group.label),
                field("hint", group.hint),
                field("default", group.default),
                field("default_source", group.default_source),
            )
        )
        for model in group.models:
            lines.append(
                row(
                    "model",
                    field("group", group.id),
                    field("id", model.id),
                    field("label", model.label),
                    field("recommended", _flag(model.recommended)),
                    field("is_default", _flag(model.id == group.default)),
                    field("origin", model.origin),
                )
            )
    return "\n".join(lines)


def _load_instance_config(base_dir: str = "") -> tuple[dict[str, Any] | None, str]:
    """读实例配置；返回 ``(cfg 或 None, 读不到的原因)``。

    **不吞异常、不静默**：失败原因交回调用方（用 ``2>/dev/null`` 吞掉就等于
    把「框架坏了」伪装成「框架说没有候选」）。
    """
    try:
        from shepherd.config_loader import load_instance_config
    except Exception as exc:  # 解释器缺依赖（如 yaml）⇒ 读不到
        return None, f"import shepherd.config_loader 失败：{exc}"
    try:
        cfg = load_instance_config(base_dir or None)
    except Exception as exc:
        return None, f"load_instance_config({base_dir or '默认实例目录'}) 失败：{exc}"
    return (cfg if isinstance(cfg, dict) else {}), ""


def _render_text(catalog: Catalog) -> str:
    """给人眼看的纯文本渲染（安装器有自己的菜单渲染，这里只用于排查）· Debug view."""
    lines: list[str] = []
    for group in catalog.groups:
        head = group.label if not group.id else f"{group.label}（{group.id}）"
        lines.append(head + (f" · {group.hint}" if group.hint else ""))
        for model in group.models:
            mark = "（默认）" if model.id == group.default else ""
            note = f"  # {model.note}" if model.note else ""
            lines.append(f"  - {model.id}{mark}{note}")
    if catalog.default:
        lines.append(
            f"全局默认：{catalog.default}"
            f"（来源：{catalog.default_source}，分组：{catalog.default_provider or '-'}）"
        )
    else:
        lines.append("全局默认：无（不替你猜 —— 菜单里用手动输入）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """安装器内联 python 的入口 · Entry point for the installer.

    用法（安装器里只按这三种用，**不新增面向用户的命令行面**）::

        python -m shepherd.providers.model_catalog --lines [--home <实例目录>]   # 菜单
        python -m shepherd.providers.model_catalog --json  [--home <实例目录>]   # 排查
        python -m shepherd.providers.model_catalog         [--home <实例目录>]   # 人看的

    ``--lines`` 是**行协议**（:func:`render_lines`）：安装器菜单读它 —— 纯 shell 就能逐行
    取字段，不必引 jq 之类的解析器。``--home`` 不给 ⇒ 用 ``SHEPHERD_HOME``（默认实例目录）。

    退出码：``0`` = 已读到实例配置；``2`` = **调不到**（stderr 带原因，stdout 仍给内置名单）
    —— 让调用方能区分「调不到」与「没有候选」；``--lines`` 里这条另写在 ``status`` /
    ``reason`` 两行上（调用方合并了 stderr 的场合也能取到原因）。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    as_lines = "--lines" in args
    rest = [a for a in args if a not in ("--json", "--lines")]
    base_dir = ""
    if rest:
        if rest[0] in ("--home", "--dir") and len(rest) > 1:
            base_dir = rest[1]
        elif not rest[0].startswith("-"):
            base_dir = rest[0]

    cfg, reason = _load_instance_config(base_dir)
    if reason:
        print(f"[model_catalog] 调不到实例配置：{reason}", file=sys.stderr)
        print("[model_catalog] 以下只含框架内置名单（不代表实例没有模型）", file=sys.stderr)

    catalog = load_catalog(cfg if cfg is not None else {})
    if as_lines:
        print(
            render_lines(
                catalog,
                status=LINE_STATUS_OK if cfg is not None else LINE_STATUS_UNREADABLE,
                reason=reason,
            )
        )
    elif as_json:
        payload = catalog.to_dict()
        payload["instance_config"] = {
            "loaded": cfg is not None,
            "base_dir": base_dir,
            "reason": reason,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_render_text(catalog))
    return EXIT_OK if cfg is not None else EXIT_UNREADABLE


if __name__ == "__main__":  # pragma: no cover - 由安装器内联 python 调用
    raise SystemExit(main())
