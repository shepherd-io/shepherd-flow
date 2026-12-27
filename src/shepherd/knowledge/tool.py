"""项目知识库只读入口 · ``knowledge`` tool — view / search.

设计依据 · Design: ``docs/design/project-kb-search.md`` §十
上游 · Upstream: ``knowledge/search.py``（入口加载 / 事实表 / ripgrep 检索）

一个工具两个动作（同一对象「一个项目的知识库」、同为零副作用、动作数 ≤ 2 ——
不再去扩 ``workspace`` 的七个动作）:

  =========  ===========  =====================================================
  action     风险          做什么
  =========  ===========  =====================================================
  ``view``   read_only    加载 ``PROJECT.md`` + ``facts.yaml``（入口受 2000 token 硬上限）
  ``search`` read_only    按检索词全文检索，命中带 ``path`` / ``line`` / ``snippet``
  =========  ===========  =====================================================

三条不变量（落在代码里，不靠调用方自觉）:

  * **只读** —— 不写知识库、不建目录、不碰 ``project_kb`` 绑定：本模块**只有**
    调用 ``search`` 的三个读函数，没有任何写路径；
  * **不猜项目** —— 没有 project ⇒ 直接报错；**引用**（内部 id / ``project_key`` / 项目名）
    统一走 ``flow/projects.py::resolve_project_ref``，歧义（命中多个项目）或未知各自显式
    报错 —— 未知 ≠「项目存在但没建库」；没有 ``project_kb.repo_path`` ⇒ 走
    ``search.resolve_kb_root`` 的本地化报错。**绝不**拿当前 CWD 或团队知识库顶替项目
    知识库：猜错等于把别人的知识当本项目的答案；
  * **不给半截** —— ``PROJECT.md`` 超硬上限 / 缺失 ⇒ 该字段 ``null`` + 原因进
    ``warnings``（截断后的入口会缺索引条目，读它的人以为自己看全了）。

形状稳定：所有返回都是 JSON 字典，``status`` ∈ ``ok`` / ``partial`` / ``error``；
错误一律带 ``error``（机器码）+ ``message``（可读原因），调用方无需分支猜结构。

灰度门禁（``knowledge.enabled`` · ``docs/design/kb-rollout-canary.md`` 三）:
    本工具是知识库的**生产读入口**，因此它**自己**受灰度开关约束 —— 入口第一件事是读
    ``shepherd.rollout.knowledge_enabled()``（沿用 ``load_feature_flag``，live 生效；
    ``agent`` 取当前 profile，与 ``gateway/core.py`` 读 ``project_domain`` 同一口径）。
    关 ⇒ 直接返回结构化「未启用」回执（``enabled=false`` / ``reason`` / ``error`` 都是
    ``knowledge_disabled`` + 可读 ``hint``），**不读任何文件、不探测目录** —— 与
    ``rollout.search_knowledge`` / ``rollout.scaffold_knowledge`` 的「关 = 回到接线前」
    同一语义；开 ⇒ 行为与接线前逐字一致。

边界（**不做** · Out of scope）:

  * 不建库（``scaffold.scaffold_project_kb`` 仍需人显式确认）；
  * 不写候选知识（``workspace`` 工具的 ``knowledge`` 落点 / ``knowledge/inbox.py``）；
  * 不做语义检索（一期只有字面全文检索，见 ``search.py`` §八）。
"""

from __future__ import annotations

import json
from typing import Any

from ..flow.projects import (
    PROJECT_REF_AMBIGUOUS,
    resolve_project_ref,
)
from ..locales import LocaleManager
from ..tools.tool_policy import (
    CLASS_READ,
    RISK_READ_ONLY,
    declare,
)
from . import search as kb_search

#: 动作词表（与 ``input_schema`` 的 enum 同源 —— 加动作只改这一处）.
KNOWLEDGE_ACTIONS: tuple[str, ...] = ("view", "search")

#: ``status`` 取值 · The three shapes of a successful-ish answer.
STATUS_OK = "ok"            # 全部字段加载成功
STATUS_PARTIAL = "partial"  # 有告警，但仍有东西可读（例如入口超限、事实表正常）
STATUS_ERROR = "error"      # 什么都没读到 / 调用非法

#: 机器码 · Machine-readable error codes（调用方按它分支，不解析文案）.
ERROR_PROJECT_REQUIRED = "project_required"
#: 项目引用（id / project_key / name）解析不到任何项目 —— **不是**「项目没建库」.
ERROR_PROJECT_NOT_FOUND = "project_not_found"
#: 项目引用同时命中多个不同项目 —— fail closed，列出候选，绝不替调用方挑一个.
ERROR_PROJECT_AMBIGUOUS = "project_ambiguous"
ERROR_QUERY_REQUIRED = "query_required"
ERROR_UNKNOWN_ACTION = "unknown_action"
ERROR_KB_UNAVAILABLE = "knowledge_unavailable"   # 未建库 / 目录不存在 / 检索失败
ERROR_KB_UNREADABLE = "kb_unreadable"            # 库在，但入口与事实表都读不出来
#: 灰度门禁未开 · The rollout flag ``knowledge.enabled`` is off（与
#: ``rollout.search_knowledge`` / ``rollout.scaffold_knowledge`` 的 ``reason`` 同一个值）.
ERROR_KB_DISABLED = "knowledge_disabled"


def _json(payload: dict[str, Any]) -> str:
    """返回体统一 JSON（中文不转义，便于模型直接引用）."""
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def _error(code: str, message: str, **extra: Any) -> str:
    """错误回执 —— ``status=error`` + 机器码 + 可读原因（形状与成功体同族）."""
    return _json({"status": STATUS_ERROR, "error": code, "message": message, **extra})


def _knowledge_enabled() -> bool:
    """灰度门禁：读 ``rollout.knowledge_enabled()``（live；沿用 ``load_feature_flag``）.

    ``agent`` 口径＝**当前 profile**（``security.roles.current_profile_id()`` —— 与
    ``gateway/core.py`` 读 ``project_domain`` 时传的 profile 同一口径 ⇒ 灰度维度
    「哪只羊」对得上）。读失败由 ``rollout.flag`` 按「关」处理（fail-closed）。
    """
    from .. import rollout
    from ..security.roles import current_profile_id

    return rollout.knowledge_enabled(agent=current_profile_id())


def _disabled(action: str, locales: LocaleManager) -> str:
    """关时的结构化回执 —— 零副作用：**不读文件、不探测目录**（连路径都不解析）.

    字段口径与 ``rollout.search_knowledge`` / ``rollout.scaffold_knowledge`` 对齐
    （``enabled=False`` + ``reason="knowledge_disabled"``），另给 ``error``（与
    ``_error`` 同族）与 ``hint``（怎么开启）。键名 / 布尔字面量走占位符注入
    （单一真源 ``rollout.KNOWLEDGE_ENABLED``）。
    """
    from ..rollout import KNOWLEDGE_ENABLED

    return _error(
        ERROR_KB_DISABLED,
        locales.t("knowledge.tool_disabled", flag=KNOWLEDGE_ENABLED, off="false"),
        enabled=False,
        reason=ERROR_KB_DISABLED,
        hint=locales.t(
            "knowledge.tool_disabled_hint", flag=KNOWLEDGE_ENABLED, on="true"
        ),
        action=action,
    )


async def _handler(
    action: str = "",
    project: str = "",
    query: str = "",
    glob: str = "",
    limit: int = 0,
    context: int = kb_search.DEFAULT_CONTEXT,
) -> str:
    """读一个项目的知识库 · Read one project's knowledge base.

    Args:
        action: ``view``（入口 + 事实表）/ ``search``（全文检索）。
        project: 项目引用（**必填**）—— 内部 id / ``project_key`` / 项目名，解析成唯一项目；
            歧义或未知显式报错（不猜当前项目）。
        query: ``search`` 的**字面**检索词（不做正则解释）。
        glob: ``search`` 的路径过滤（如 ``decisions/*.md``；空 = 整库）。
        limit: ``search`` 的结果条数上限（``0`` = 默认 20）。
        context: ``search`` 每条命中上下各带几行（``0`` = 只要匹配行）。

    Returns:
        JSON 字符串 —— ``{"status": "ok"|"partial"|"error", ...}``。
    """
    locales = LocaleManager()
    name = (action or "").strip().lower()
    # ⚠️ 门禁在**入口第一件事**：关 ⇒ 连路径都不解析（不读文件 / 不探测目录），
    #    与 rollout 的受门禁入口同一「关 = 回到接线前」语义。
    if not _knowledge_enabled():
        return _disabled(name, locales)

    if name not in KNOWLEDGE_ACTIONS:
        return _error(
            ERROR_UNKNOWN_ACTION,
            locales.t("knowledge.tool_unknown_action", action=(action or "(empty)")),
        )

    ref = (project or "").strip()
    if not ref:
        # 🔴 不猜项目：CWD / 团队知识库都不是「这个项目的知识库」
        return _error(
            ERROR_PROJECT_REQUIRED,
            locales.t("knowledge.tool_project_required"),
            action=name,
        )

    # 项目引用解析（docs/design/project-kb-search.md §十）：接受内部 id / project_key /
    # 项目名 —— 统一走 ``flow/projects.py::resolve_project_ref``（全仓唯一解析点：
    # 三种形态同时比对，歧义 fail closed，未知 ≠「项目存在但没建库」）。
    resolved = resolve_project_ref(ref)
    if resolved.outcome == PROJECT_REF_AMBIGUOUS:
        return _error(
            ERROR_PROJECT_AMBIGUOUS,
            locales.t(
                "knowledge.tool_project_ambiguous",
                project=ref,
                count=len(resolved.candidates),
            ),
            action=name,
            project=ref,
            candidates=[_candidate(p) for p in resolved.candidates],
        )
    if resolved.project is None:
        return _error(
            ERROR_PROJECT_NOT_FOUND,
            locales.t("knowledge.tool_project_not_found", project=ref),
            action=name,
            project=ref,
        )
    pid = resolved.project.id

    if name == "view":
        return _view(pid, locales, project_ref=ref)
    return _search(pid, query, glob, limit, context, locales, project_ref=ref)


def _candidate(project: Any) -> dict[str, str]:
    """歧义候选（机器可读，足以让调用方自己改对）—— id / name / project_key."""
    return {
        "id": str(getattr(project, "id", "") or ""),
        "name": str(getattr(project, "name", "") or ""),
        "project_key": str(getattr(project, "project_key", "") or ""),
    }


def _view(project_id: str, locales: LocaleManager, *, project_ref: str = "") -> str:
    """``view`` —— 入口 MOC + 机器事实（各自失败各自进 ``warnings``）."""
    echoed_ref = project_ref or project_id
    try:
        root = kb_search.resolve_kb_root(project_id=project_id)
    except kb_search.KnowledgeError as exc:
        return _error(
            ERROR_KB_UNAVAILABLE,
            str(exc),
            action="view",
            project=project_id,
            project_ref=echoed_ref,
        )

    warnings: list[str] = []
    doc: kb_search.ProjectDoc | None = None
    try:
        doc = kb_search.load_project_md(root=root)
    except kb_search.KnowledgeError as exc:  # ProjectMdTooLarge 也是 KnowledgeError
        warnings.append(str(exc))

    facts: dict[str, Any] | None = None
    try:
        facts = kb_search.load_facts(root=root)
    except kb_search.KnowledgeError as exc:
        warnings.append(str(exc))

    loaded = doc is not None or facts is not None
    payload: dict[str, Any] = {
        "status": STATUS_OK if not warnings else (STATUS_PARTIAL if loaded else STATUS_ERROR),
        "action": "view",
        "project": project_id,
        "project_ref": echoed_ref,
        "root": str(root),
        "project_md": doc.as_dict() if doc is not None else None,
        "facts": facts,
        "warnings": warnings,
    }
    if not loaded:
        # 库在，但入口与事实表都读不出来 ⇒ 不是「空库」，是「读不了」，要说清
        payload["error"] = ERROR_KB_UNREADABLE
        payload["message"] = locales.t(
            "knowledge.tool_kb_unreadable",
            details="; ".join(warnings),
        )
    return _json(payload)


def _search(
    project_id: str,
    query: str,
    path_glob: str,
    limit: int,
    context: int,
    locales: LocaleManager,
    *,
    project_ref: str = "",
) -> str:
    """``search`` —— 全文检索（命中必须带 ``path`` + ``line`` + ``snippet``）."""
    echoed_ref = project_ref or project_id
    text = (query or "").strip()
    if not text:
        return _error(
            ERROR_QUERY_REQUIRED,
            locales.t("knowledge.tool_query_required"),
            action="search",
            project=project_id,
            project_ref=echoed_ref,
        )
    globs = (path_glob or "").strip() or None
    # 模型偶尔把数字写成字符串（"5"）—— 解析不了就按缺省走，不因为一个类型偏差
    # 让整个检索失败（缺省是安全的：默认 20 条 / 上下 2 行）。
    try:
        asked = int(limit or 0)
    except (TypeError, ValueError):
        asked = 0
    try:
        lines_around = int(context)
    except (TypeError, ValueError):
        lines_around = kb_search.DEFAULT_CONTEXT
    cap = asked if asked > 0 else kb_search.DEFAULT_MAX_RESULTS
    try:
        root = kb_search.resolve_kb_root(project_id=project_id)
        hits = kb_search.search_project(
            text,
            globs,
            cap,
            max(0, lines_around),
            root=root,
        )
    except kb_search.KnowledgeError as exc:
        return _error(
            ERROR_KB_UNAVAILABLE,
            str(exc),
            action="search",
            project=project_id,
            project_ref=echoed_ref,
        )
    return _json({
        "status": STATUS_OK,
        "action": "search",
        "project": project_id,
        "project_ref": echoed_ref,
        "root": str(root),
        "query": text,
        "glob": globs or "",
        "count": len(hits),
        "hits": hits,
        "warnings": [],
    })


knowledge: dict[str, Any] = {
    "name": "knowledge",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）─────────
    # 两个动作都是只读、免审批、汇总回合可用 —— 读知识库不该比读文件更难。
    "policy": declare(
        tool="knowledge",
        actions={
            "view": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "search": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
        },
        hint="knowledge-read",
    ),
    "description": (
        "读**某个项目**已有知识库的只读入口 · Read-only entry to a project's "
        "knowledge base (one tool, two actions).\n\n"
        "ACTION view: 按项目引用（id / 项目 KEY / 项目名均可）加载入口文件 PROJECT.md 与"
        "机器事实 facts.yaml。"
        "入口有 2000 token 硬上限：超限/缺失时对应字段为 null，原因写进 warnings"
        "（不返回半截入口）。\n"
        "ACTION search: 按项目引用 + query 做**字面**全文检索（中文两字词可命中），"
        "可选 glob 过滤路径、limit 限条数、context 定上下文行数；每条命中都带 "
        "path + line + snippet（引用必须能指回原文，不许说「文档里提到过」）。\n\n"
        "🔒 只读：不写知识库、不建目录、不改 project_kb 绑定；建成知识库要人显式确认"
        "（workspace 工具的 knowledge 落点写候选知识，见 inbox）。\n"
        "❗ 不猜项目：没有 project、引用不存在或同时命中多个项目 ⇒ 直接报错"
        "（project_required / project_not_found / project_ambiguous，后者带候选清单），"
        "绝不拿当前目录或团队知识库顶替项目知识库。项目存在但没建库才是 "
        "knowledge_unavailable。"
        "⚙️ 灰度门禁：knowledge.enabled 关着时本工具不读任何文件，直接返回 "
        "error=knowledge_disabled（开开关后再调）。\n"
        "Read-only: never writes the KB, never creates directories, never touches the "
        "project_kb binding. Accepts a project id, project_key or project name (resolved "
        "to one project; ambiguous references fail closed with candidates). It never "
        "guesses a project: no project, an unknown reference, or a reference matching "
        "several projects is an error — the CWD and the team knowledge base are NOT "
        "substitutes for a project KB."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(KNOWLEDGE_ACTIONS),
                "description": (
                    "操作类型 · Action: view（入口 + 事实表）/ search（全文检索）"
                ),
            },
            "project": {
                "type": "string",
                "description": (
                    "项目引用（必填）：项目 id、项目 KEY（如 XL）或项目名 —— 解析为唯一"
                    "项目后读它的知识库；歧义或未知会显式报错（先用 project_list 查）· "
                    "Project reference (required): internal id, project_key or name; "
                    "resolved to one project (ambiguous/unknown ⇒ explicit error)"
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "search 的字面检索词 · Literal search term for search "
                    "（不做正则解释；中文两字词照常命中）"
                ),
            },
            "glob": {
                "type": "string",
                "description": (
                    "search 的路径过滤 · Path filter, e.g. decisions/*.md "
                    "（空 = 整库）"
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 0,
                "description": "search 结果条数上限（0 = 默认 20）· Max hits",
            },
            "context": {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "search 每条命中上下各带几行（0 = 只要匹配行）· Context lines"
                ),
            },
        },
        "required": ["action", "project"],
    },
    "handler": _handler,
}
