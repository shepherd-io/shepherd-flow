"""审批作用域 · 模式键与可记忆判定（0.8.0 · #213 · M1）.

设计 · Design: docs/design/approval-scope.md §4.2 / §5.

本模块是**纯函数层**：不落库、不发卡、不改审批状态、不做迁移（存储与接线是
M2–M4）。唯一入口 :func:`derive_scope_hint` 回答一个问题：

    这张审批卡「若批准，能不能记住这一类」？能 ⇒ 返回 :class:`ScopeHint`
    （模式键 + 人话标签 + 闭集证据 + 会话/身份）；不能 ⇒ ``None``。

不变量 · Invariants:
  - **默认不可记忆**（正向白名单，不是黑名单）：只有同时满足 §5.1 全部硬门槛、
    证据 ≠ ``none``（§5.2）、扫描完整（§5.3）才返回 hint；任何异常 ⇒ ``None``
    （fail-closed，绝不因为 scope 逻辑抛错而把命令放过去或卡死）。
  - **判据不新写**：词表 / 拆分 / 取源 / 命中 / 写检测全部来自
    ``security/self_guard.py`` 的既有函数（经 :func:`..security.self_guard.scope_probe`
    小接口），本模块只做闭集门槛与归一化。
  - **键里没有正文**（I7）：``pattern_key = "{category}|{verb}|{form}|{target}|{evidence}"``
    —— 命令正文 / SQL 全文 / 源码 / 时间戳 / 临时参数值都不进键。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from ..security import self_guard as _sg

__all__ = [
    "ALLOWED_ACTION",
    "EVIDENCE_CLOSED",
    "FORM_CLOSED",
    "PATTERN_KEY_MAX",
    "PATTERN_LABEL_MAX",
    "READ_ONLY_VERBS",
    "ScopeHint",
    "derive_scope_hint",
]

#: 唯一允许的审批动作名（§5.1 #1）· The only memorizable approval action.
ALLOWED_ACTION = "code.modify"

#: 模式键长度上限（§4.2 归一化细则 6）· Pattern key length bound.
PATTERN_KEY_MAX = 512

#: 人话标签长度上限（§9.4）· Pattern label length bound.
PATTERN_LABEL_MAX = 120

#: 调用形态闭集（§4.2 ``form``）· Closed set of invocation forms.
FORM_CLOSED = frozenset({"c", "heredoc", "stdin", "script", "module", "unparsed", "cli"})

#: 只读证据闭集（§5.2）· Closed set of read-only evidence tags.
EVIDENCE_CLOSED = frozenset({"ro", "select", "readverb", "none"})

#: 只读 shell 动词集（§5.2 ``readverb``）—— 设计钉死的闭集（不另加：
#: ``sed`` 带 ``-i`` 就是写；``awk`` 可 ``system()``）.
READ_ONLY_VERBS = frozenset({
    "cat", "ls", "head", "tail", "grep", "rg", "find", "stat", "wc",
    "file", "du", "df", "diff", "jq",
})

#: 证据人话标签（§8.2 ``pattern_label`` 的 evidence_label）.
_EVIDENCE_LABEL: dict[str, str] = {
    "ro": "mode=ro",
    "select": "SELECT",
    "readverb": "只读命令",
    "none": "",
}

#: ``target`` / ``verb`` 里出现即不可归一化（shell 展开未解析 ⇒ 不可记忆）.
_UNRESOLVED_CHARS = ("$", "*", "?", "(", "`")

_TARGET_OTHER = "other"


@dataclass(frozen=True)
class ScopeHint:
    """一张可记忆审批卡的模式提示 · Pattern hint for one memorizable request.

    字段按设计 §4.2 / §11 M1：``pattern_key`` · ``pattern_label`` · ``verb`` ·
    ``form`` · ``target`` · ``evidence`` · ``session_id`` · ``profile``。
    """

    pattern_key: str
    pattern_label: str
    verb: str
    form: str
    target: str
    evidence: str
    session_id: str
    profile: str


def derive_scope_hint(tool_name: str, command: str, result) -> Optional[ScopeHint]:
    """派生作用域提示 · Derive the scope hint for an approval request.

    Args:
        tool_name: 工具名（硬门槛：必须 ``terminal``）。
        command: 被审批的命令原文（terminal 的 target）。
        result: :class:`..security.self_guard.GuardResult` —— 自防护对这条命令
            的判据结论（``decision`` / ``category`` / ``target_class`` 是硬门槛）。

    Returns:
        :class:`ScopeHint`（可记忆）；不可记忆 / 判不出来 / 任何异常 ⇒ ``None``。
    """
    try:
        return _derive(tool_name, command, result)
    except Exception:  # noqa: BLE001 - I1：判不出来一律 once（fail-closed）
        return None


# ── 内部 · Internals ────────────────────────────────────────────────────────


def _derive(tool_name: str, command: str, result) -> Optional[ScopeHint]:
    if result is None or not isinstance(command, str) or not command.strip():
        return None
    if tool_name != "terminal":
        return None
    # 只处理**审批档**的 self_modify / other（§5.1 #1–#4）；allow / deny 永不参与
    # （I2：能证明只读的直接放行，写与拒绝永不记忆）。
    if not getattr(result, "blocked", False):
        return None
    if getattr(result, "decision", "") != "approval":
        return None
    if _sg.approval_action_name(result) != ALLOWED_ACTION:
        return None
    if getattr(result, "category", "") != "self_modify":
        return None
    if getattr(result, "target_class", "") != _TARGET_OTHER:
        return None

    profile = _session_profile()
    if not profile:
        return None  # X7：身份未知 ⇒ 不可记忆（I4 不跨 profile）

    probe = _sg.scope_probe(command)

    # §5.1 #5：命中必须是**目录级**（保护文件是铁底线，不在此列）。
    if not probe.hits or probe.hits[0][1] != "dir":
        return None
    # §4.2 细则 5：多命中不同保护根 ⇒ 不可记忆；未命中保护根（悬空）亦拒绝。
    if len(probe.hit_roots) != 1:
        return None

    # §5.1 #6：写信号 ⇒ 不可记忆（X2）。
    if (
        probe.write_target
        or probe.sqlite3_write
        or probe.write_sql_word
        or probe.write_pragma
        or probe.verdict == "write"
    ):
        return None

    # §5.3：扫描不完整 ⇒ 不可记忆（X3）。
    if not probe.scan_complete:
        return None

    # §4.2：归一化（细则 1–3）。
    target = _normalize_target(probe.hits[0][0])
    verb = (probe.verb or "").strip().lower()
    form = _normalize_form(probe.form)
    if not target or not verb or not form:
        return None

    # §4.2 细则 4 + §5.3：shell 展开 / 通配 / 命令替换的命中 ⇒ 不可记忆。
    if probe.unresolved_hit or _unresolved(verb) or _unresolved(target):
        return None

    # §5.2：只读证据闭集（none ⇒ 不可记忆 · X1）。
    evidence = _evidence(probe, verb)
    if evidence == "none":
        return None

    pattern_key = f"self_modify|{verb}|{form}|{target}|{evidence}"
    if len(pattern_key) > PATTERN_KEY_MAX:
        return None  # §4.2 细则 6

    label = _pattern_label(verb, form, target, evidence)
    return ScopeHint(
        pattern_key=pattern_key,
        pattern_label=label,
        verb=verb,
        form=form,
        target=target,
        evidence=evidence,
        session_id=_sg.session_id(),
        profile=profile,
    )


def _session_profile() -> str:
    """发起请求的 profile（归因身份）· Requester profile id.

    ``requester`` 口径：设计写 ``agent:<profile>``，实际接线传的是裸 profile id
    （``run_feishu`` / cron 的 ``session_agent_profile()``）—— 两种写法都归一到
    同一个 profile id。空 / ``unknown`` ⇒ 空串（不可记忆 · X7）。
    """
    raw = (_sg.session_agent_profile() or "").strip()
    if raw.startswith("agent:"):
        raw = raw[len("agent:"):].strip()
    if not raw or raw.lower() == "unknown":
        return ""
    return raw


def _normalize_target(path: str) -> str:
    """路径归一：expanduser → normpath → 去尾斜杠 → 家目录前缀换成 ``~``."""
    raw = (path or "").strip()
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    norm = os.path.normpath(expanded)
    if norm.endswith(os.sep) and norm != os.sep:
        norm = norm.rstrip(os.sep)
    home = os.path.normpath(os.path.expanduser("~"))
    if norm == home:
        return "~"
    if norm.startswith(home + os.sep):
        return "~" + norm[len(home):]
    return norm


def _normalize_form(raw: str) -> str:
    """self_guard 形态 → 闭集 ``c|heredoc|stdin|script|module|unparsed|cli``.

    与 ``_extract_code_exec_source`` 的 ``form`` 同一份取值：非 Python 执行体的
    ``family:form`` 前缀（``shell:c`` / ``node:e`` / ``make:recipe``）去掉前缀
    后映射进闭集；``e``（``perl -e``）归 ``c``（内联）；无代码形态 ⇒ ``cli``。
    """
    value = (raw or "").strip().lower()
    if not value:
        return "cli"
    if ":" in value:
        value = value.split(":", 1)[1]
    if value == "e":
        return "c"
    if value in FORM_CLOSED:
        return value
    # 确认是代码执行但形态不认识 ⇒ 按 unparsed（不可记忆，fail-closed）
    return "unparsed"


def _unresolved(text: str) -> bool:
    return any(ch in text for ch in _UNRESOLVED_CHARS)


def _evidence(probe, verb: str) -> str:
    """只读证据闭集，按 §5.2 次序取第一条命中（ro > select > readverb > none）."""
    if probe.ro_uri:
        return "ro"
    if probe.select_trace:
        return "select"
    if verb in READ_ONLY_VERBS:
        return "readverb"
    return "none"


def _pattern_label(verb: str, form: str, target: str, evidence: str) -> str:
    """人话标签（§8.2）：``{verb} {form} · {target} · {evidence_label}``.

    绝不含命令正文 / SQL 全文（I7）—— 四个字段都是闭集值或归一化后的路径。
    """
    label = f"{verb} {form} · {target} · {_EVIDENCE_LABEL.get(evidence, '')}".strip()
    if len(label) > PATTERN_LABEL_MAX:
        label = label[: PATTERN_LABEL_MAX - 1] + "…"
    return label
