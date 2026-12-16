"""Tool registry — register tools, get Anthropic-format schemas, execute by name.

Supports optional ApprovalEngine hook (Observer pattern) — injected via
``set_approval_engine()``. When set, tool execution is gated by approval checks.
Without it, behavior is unchanged from the original registry.

Design: docs/design/tool-system.md
"""

from __future__ import annotations

import difflib
import inspect
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from . import tool_policy

# How close a requested name must be to a registered one before we suggest it.
# 0.5 is deliberately loose: a typo like ``cron_tool`` → ``cron`` should be
# caught, while unrelated names stay silent (no misleading suggestions).
_CLOSE_MATCH_CUTOFF = 0.5
_CLOSE_MATCH_LIMIT = 3

# ── 本轮工具摘要的结果词 · Outcome vocabulary for the turn digest ────────
# 🔴 词表真源在 ``shepherd.gateway.tool_digest``（``OUTCOMES``）—— 这里复制成
#    字面量是为了**不在 tools 层引入 gateway 的导入**（gateway 反向 import
#    tools 是既有事实，见 gateway/review_agent.py ⇒ 顶层互相 import 会成环）。
#    两边的一致性由 tests/test_tool_digest.py 守护。
_OUTCOME_OK = "ok"
_OUTCOME_FAILED = "failed"
_OUTCOME_REFUSED = "refused"
_OUTCOME_UNKNOWN = "unknown"



@dataclass
class ToolCallRecord:
    """一次工具调用的审计记录 · Audit record for one tool call.

    Used by PostLoopGuard to cross-validate the LLM response against the
    flow manifest's required tool calls.
    """
    tool_name: str
    success: bool
    error: str = ""
    result: Any = None
    input: dict[str, Any] = field(default_factory=dict)


# ── 过渡期：从「工具返回的字符串」里认出失败 · Transitional failure sniffing ──
#
# 🔴 病灶（#15 评审 §2.3）：``success`` 原本只看 handler 有没有**抛异常**。
#    而工具契约是「返回字符串」，失败时 handler 自己 ``return "Error: ..."``
#    （全仓至少 33 处）⇒ 调用记录写成 ``success=True``，审计与「本轮工具摘要」
#    从此分不清失败与成功，``PostLoopGuard`` 的轨迹也被污染。
#
# 过渡方案（本函数）：认**两种**机器可判的失败形态，置 ``success=False``。
# 结构性方案（下一 minor）：handler 返回结构化 ``ToolResult(ok, content, error)``，
# registry 只认那个契约，不再靠字符串猜 —— 字符串嗅探必然漏（例如命令自己
# 打印 "Error:" 的合法输出、超时）。
_ERR_TEXT_PREFIX = ("error:", "error ", "❌")
#: terminal 失败时**不**返回 Error 串，而是把退出码追加成最后一行（见
#: ``tools/terminal.py`` 的 ``[exit code: N]``）。这一行是它的失败签名。
_EXIT_CODE_RE = re.compile(r"^\[exit code: (-?\d+)\]$")


def detect_failure_text(result: Any) -> str:
    """工具返回值是否**自述失败** ⇒ 返回摘要（非空 = 失败）；否则 ``""``。

    只认两种形态，且都要求出现在**首/末行**（不扫正文 —— 正文里出现
    ``Error:`` 是合法输出，例如 ``grep`` 的结果或一段日志）：

    1. 首行以 ``Error:`` / ``Error `` / ``❌`` 开头（``read_file`` 的「文件不存在」、
       ``web_search`` 的网络错误、``write_signal`` 未初始化……）；
    2. 末行是 ``[exit code: N]`` 且 N≠0（``terminal`` 的命令失败）。

    非字符串（结构化返回值）一律当作成功 —— 结构化契约由后续 ``ToolResult`` 承担。
    超时（``⏱️ 命令在 Ns 后被终止``）**不**在此列：它既可能成功了大半也可能是失败，
    按「未知」处理比按任一档猜测都诚实（见本卡 summary 的未决风险）。
    """
    if not isinstance(result, str) or not result:
        return ""

    lines = [ln.strip() for ln in result.splitlines() if ln.strip()]
    if not lines:
        return ""

    head = lines[0].lower()
    if head.startswith(_ERR_TEXT_PREFIX):
        return lines[0][:500]

    tail = lines[-1]
    match = _EXIT_CODE_RE.match(tail)
    if match is not None and int(match.group(1)) != 0:
        return f"command exited with code {match.group(1)}"
    return ""


def _accepted_params(handler: Any) -> tuple[set[str], bool]:
    """→ ``(可接受的关键字参数名, 是否接受任意关键字 **kwargs)``。

    为什么要有这一步：模型偶尔会**猜参数名**。实测：它给 `terminal` 传了 `timeout`
    （而当时 terminal **没有**这个参数）⇒ `_handler() got an unexpected keyword
    argument 'timeout'` ⇒ **整条调用失败**，模型只看到一句裸 TypeError，既不知道
    错在哪，也不知道"那到底该传什么"。

    这里把话说在**执行之前**：不支持的参数点名列出，支持的也一并列出，并明确
    「本条未执行」—— 模型一次就能改对，而不是猜第二遍（示例见
    ``docs/design/tool-system.md`` §工具边界登记）。
    """
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):          # 内建 / C 扩展 ⇒ 不拦
        return set(), True
    names = {
        p.name
        for p in sig.parameters.values()
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    }
    accepts_any = any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values())
    return names, accepts_any


class ToolRegistry:
    """Holds a set of named tools and provides Anthropic-format tool schemas.

    Each tool is a dict with keys: ``name``, ``description``, ``input_schema``,
    and ``handler`` (an async callable).

    Optional approval integration: call ``set_approval_engine()`` to gate tool
    execution behind security approval checks.
    """

    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}
        self._approval_engine: Any = None   # ApprovalEngine instance
        self._audit_logger: Any = None      # AuditLogger instance
        self._session_id: str = ""
        self._tool_call_records: list[ToolCallRecord] = []
        # ➕ 工具策略 · Tool policy（docs/design/story-authority.md §6.2 · 汇总模式工具集收窄）
        # ``None`` = **接线前**：不过滤、不拦截（工具集与现状逐字相同）。
        self._policy: Any = None

    def get_tool_call_records(self) -> list[ToolCallRecord]:
        """Return the accumulated tool call audit trail for this loop."""
        return self._tool_call_records

    def _record(self, record: ToolCallRecord, *, outcome: str = _OUTCOME_OK) -> None:
        """收一条工具调用进审计链，**并喂本轮工具摘要** · Audit + turn digest.

        🔴 **两条链同源**：本轮工具摘要
        (:mod:`shepherd.gateway.tool_digest`) 取的就是审计链里这一条本身 ——
        摘要里的一行必须是**真实发生过的**调用（含被拦下/不存在的那些，
        它们同样标成「未执行」如实报出），不是模型自述、也不是另记一份。

        Args:
            record: 审计记录（与 ``PostLoopGuard`` 读的是同一份）。
            outcome: 结果词（词表真源在 ``tool_digest.OUTCOMES``）：
                ``ok`` / ``failed`` / ``refused`` / ``unknown``。

        🔴 摘要层是**旁路**：它坏掉**绝不**能影响工具执行 / 审计链
            （懒导入 + 吞异常 —— 与其它新增层的 fail-soft 同一纪律）。
        """
        self._tool_call_records.append(record)
        try:
            from shepherd.gateway import tool_digest

            tool_digest.note(record.tool_name, record.input, outcome=outcome)
        except Exception:  # noqa: BLE001 - 摘要层绝不影响工具链
            pass

    def register(self, tool: dict[str, Any]) -> None:
        """Register a tool definition.

        Args:
            tool: A dict with ``name``, ``description``, ``input_schema``,
                ``handler`` and ``policy``.

        Raises:
            ValueError: 工具没有策略声明 / 动作风险档位非法 —— **拒绝注册**（fail-closed）。

                🔴 为什么注册期就咬人（而不是执行期兜底）：执行期的「判不出来」只能
                退到拒绝或放行，两者都是猜 —— 而且猜错的方向是**静默扩权**（一个忘了
                写风险的写盘工具照样能跑，日志里看不出它「本该被审」）。注册入口是
                唯一能让缺口在**装配时**就暴露的位置，也是新增工具的人唯一必然经过
                的一步（见 ``tool_policy.registration_problem``）。
        """
        name: str = tool["name"]
        problem = tool_policy.registration_problem(tool)
        if problem:
            raise ValueError(
                f"[tool] 拒绝注册 {name!r}：{problem}"
                f" · refusing to register a tool without a valid policy declaration"
            )
        self._tools[name] = tool

    def unregister(self, name: str) -> None:
        """移除一个动态注册的工具（list_changed 后清理消失的工具）."""
        self._tools.pop(str(name), None)

    def set_approval_engine(self, engine: Any, *, audit_logger: Any = None) -> None:
        """Inject an ApprovalEngine for security gating.

        Args:
            engine: An ApprovalEngine instance (from shepherd.security).
            audit_logger: Optional AuditLogger for recording decisions.
        """
        self._approval_engine = engine
        self._audit_logger = audit_logger

    def set_audit_logger(self, logger: Any) -> None:
        """Inject an AuditLogger for tool-call auditing.

        Independent of the approval engine: audit logging is enabled while
        approval gating stays untouched (approval engine remains None).
        """
        self._audit_logger = logger

    # ── 工具策略 · Tool policy（docs/design/story-authority.md §6.2 · 汇总模式）──────────────
    #
    # 设计原文（§L2）：「**不是叫它别做，而是让它做不了**」。
    # 策略是一个**极小的接口**（``allows(name)`` / ``deny_message(name)``）——
    # registry 不认识「汇总模式」，只认识「一次 run 的可用工具集」。
    # ⇒ 换策略 = 换行为；``None`` = 接线前。
    #
    # 🔴 收窄落在**两个面**，缺一不算「做不了」：
    #   ① ``get_schemas()`` 过滤 —— 模型**看不见**这个工具（首选防线：不诱导）
    #   ② ``execute()`` 拦截   —— 即便模型硬调（幻觉 / 旧习惯），**执行不了** + 留痕
    # 只做 ① 是「别做」，只做 ② 是「事后拒绝」；两面齐备才是「做不了」。

    def set_policy(self, policy: Any) -> None:
        """置位本次 run 的工具策略 · Set the tool policy for this run.

        Args:
            policy: 具备 ``allows(name) -> bool`` / ``deny_message(name) -> str``
                的对象；``None`` ⇒ **回到接线前**（不过滤、不拦截）。
        """
        self._policy = policy

    def policy(self) -> Any:
        """当前工具策略（``None`` = 接线前）· Current tool policy."""
        return self._policy

    def allows(self, name: str) -> bool:
        """当前策略是否允许该工具（无策略 ⇒ 一律 ``True``）· Policy check.

        给 loop 用：**被收窄的工具不该被上报**（``_reporter.tool_called`` 会向人类
        播报「正在执行 X」——而它根本没执行，那是**不实播报**）。
        无策略（接线前）⇒ 恒 ``True`` ⇒ 调用方行为逐字不变。
        """
        return self._policy_allows(name)

    def is_concurrency_safe(self, name: str, params: Any) -> bool:
        """本次调用是否声明为并发安全（一元分类器 · fail-closed）。

        读工具定义里的可选 ``is_concurrency_safe(args) -> bool``（同步纯函数；
        docs/design/tool-call-scheduling.md）：
          - 未知工具 / 无 classifier / 参数不是 dict ⇒ ``False``（独占）；
          - 分类器抛异常 / 返回值不是真布尔 ``True`` ⇒ ``False``（独占）；
          - ``True`` = 工具承诺「本次调用可与任何同样返回 ``True`` 的并列调用任意重叠」。
        """
        tool = self._tools.get(str(name))
        if not isinstance(tool, dict):
            return False
        classifier = tool.get("is_concurrency_safe")
        if not callable(classifier):
            return False
        if not isinstance(params, dict):
            return False
        try:
            verdict = classifier(params)
        except Exception as exc:  # noqa: BLE001 - 分类器坏了 ⇒ 独占 + 告警
            print(
                f"[tool] ⚠️ is_concurrency_safe failed for '{name}' — "
                f"treating as exclusive: {exc}",
                file=sys.stderr, flush=True,
            )
            return False
        return verdict is True

    def _policy_allows(self, name: str) -> bool:
        """策略判定（**fail-closed**：策略自身坏掉 ⇒ 判「不可用」）.

        为什么 fail-closed：策略只在「本次 run 已被判定为收窄态」时才存在，
        此时**放行一个没被显式允许的工具**才是真正的风险 —— 策略坏了就等于
        结构性防线坏了，那就该退到「做不了」（并**大声记日志**，绝不静默）。
        """
        if self._policy is None:
            return True
        try:
            return bool(self._policy.allows(name))
        except Exception as exc:  # noqa: BLE001 - 策略坏了 ⇒ 拒绝 + 告警
            print(
                f"[tool] ⚠️ tool policy failed for '{name}' — denying (fail-closed): {exc}",
                file=sys.stderr, flush=True,
            )
            return False

    def _policy_warn(self, text: str) -> None:
        """策略层的告警（stderr，绝不静默）· Policy-layer warning."""
        print(f"[tool] ⚠️ {text}", file=sys.stderr, flush=True)

    @staticmethod
    def _policy_denial_fallback(name: str) -> str:
        """拒绝文案全线取不到时的兜底（**仍然是拒绝**）· Last-resort refusal text."""
        return (
            f"⛔ tool '{name}' is not available in this turn (denied by the "
            f"active tool policy)."
        )

    def _policy_allows_call(self, name: str, params: dict[str, Any]) -> tuple[bool, str]:
        """**调用级**策略判定 · Call-level policy check → ``(ok, reason)``.

        名字级（:meth:`_policy_allows`）只能答「这类动作能不能做」；有些附加约束
        **只有看参数**才判得出 —— 例：汇总回合里「调度类必须绑定已有的、自己拥有的
        Story」（设计 §L2）⇒ 光看 ``send_message`` 这个名字拦不住「不带 story_id」
        的那一次调用（它等于开新会话）。

        🔴 **可选钩子**：策略没有 ``check_call`` ⇒ 一律放行（接口仍然极小，
           现有 / 第三方策略实现不受影响）。
        🔴 **fail-closed**：钩子自己炸了 ⇒ 判「不放行」+ 告警（与 :meth:`_policy_allows`
           同一纪律：策略只在收窄态下存在，放行一个判不出来的调用才是真风险）。
        """
        if self._policy is None:
            return True, ""
        hook: Any = getattr(self._policy, "check_call", None)
        if not callable(hook):
            return True, ""
        try:
            ok, reason = hook(name, params)
            return bool(ok), str(reason or "")
        except Exception as exc:  # noqa: BLE001 - 钩子坏了 ⇒ 拒 + 告警
            self._policy_warn(
                f"tool policy check_call failed for '{name}' — denying "
                f"(fail-closed): {exc}"
            )
            return False, "policy-error"

    def _refuse_by_policy(self, name: str, params: dict[str, Any], reason: str = "") -> str:
        """策略拒绝一条工具调用，并留下三层可查痕迹 · Refuse + leave a trail.

        三层留痕（静默拒绝 = 模型以为做成了，那是最坏的一类失败）：

          ① 回给模型的拒绝文案（它当轮就知道「这条走不通」）
          ② ``audit.db`` 工具审计（``approved=False`` / ``by=summary_mode``）
          ③ ToolCallRecord（同 run 的审计链，PostLoopGuard 与测试可读）

        ``reason``（可选）· 拒绝归因 —— **调用级**判定（P2.5 修订 A：调度类必须
        绑定已有的、自己拥有的 Story）要凭它说清是哪条附加约束没满足：
        文案 / 审计 / 策略的取证环都带上它（一处落痕 = 一次尝试只留一条记录）。

        Never raises: 拒绝路径本身坏掉也得把拒绝**说出来**。
        """
        try:
            message = self._policy.deny_message(name, reason=reason)
        except TypeError:
            # 策略没实现 reason 参数（接口仍是极小 ``allows`` / ``deny_message``）
            try:
                message = self._policy.deny_message(name)
            except Exception as exc:  # noqa: BLE001 - 文案层坏掉仍然是「拒绝」
                message = self._policy_denial_fallback(name)
                self._policy_warn(f"deny_message failed for '{name}': {exc}")
        except Exception as exc:  # noqa: BLE001 - 文案层坏掉仍然是「拒绝」
            message = self._policy_denial_fallback(name)
            self._policy_warn(f"deny_message failed for '{name}': {exc}")

        print(
            f"[tool] ⛔ '{name}' refused by the active tool policy — "
            f"summarise/report only (no execution in this turn)"
            + (f" [reason={reason}]" if reason else ""),
            file=sys.stderr, flush=True,
        )

        if self._audit_logger:
            try:
                self._audit_logger.log_tool_call(
                    session_id=self._session_id,
                    tool_name=name,
                    params=params,
                    risk_level="summary_mode",
                    approved=False,
                    approved_by="summary_mode",
                    duration_ms=0.0,
                    result_preview=message[:500],
                    error_msg=(
                        f"tool '{name}' narrowed away by summary turn"
                        + (f" (reason={reason})" if reason else "")
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - 审计坏了不得吞掉拒绝
                print(
                    f"[tool] ⚠️ audit log failed for policy refusal '{name}': {exc}",
                    file=sys.stderr, flush=True,
                )

        self._record(
            ToolCallRecord(
                tool_name=name,
                success=False,
                error=f"tool '{name}' narrowed away by the active tool policy",
                result=message,
                input=params,
            ),
            # **未执行** —— 摘要里必须看得出来（过程事实，不替模型遮掩）
            outcome=_OUTCOME_REFUSED,
        )

        # ④ 策略自带的有界取证环（**可选钩子**：registry 不依赖任何具体策略 ——
        #    接口保持极小 ``allows`` / ``deny_message``，有 ``on_denied`` 才回调）。
        #    ``reason`` 优先给**归因码**（调用级拒绝带得出「哪条附加约束」），
        #    没码时退回拒绝文案本身（与改动前逐字一致）。
        hook = getattr(self._policy, "on_denied", None)
        if callable(hook):
            try:
                hook(name, params=params, reason=reason or message)
            except Exception as exc:  # noqa: BLE001 - 取证坏了不得吞掉拒绝
                self._policy_warn(f"policy on_denied failed for '{name}': {exc}")
        return message

    def set_session_id(self, session_id: str) -> None:
        """Set the current session ID for audit correlation."""
        self._session_id = session_id

    def get_schemas(self) -> list[dict[str, Any]]:
        """Return tool schemas in the format expected by the Anthropic Messages API.

        Each schema dict has keys ``name``, ``description``, and ``input_schema``.

        🔴 策略不为 ``None`` 时**只返回策略允许的工具**（顺序与注册顺序一致）——
        「让模型看不见」是收窄的**首选防线**（不诱导比事后拒绝有效）。
        策略为 ``None``（接线前）⇒ 输出与改动前**逐字相同**。
        """
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["input_schema"],
            }
            for t in self._tools.values()
            if self._policy_allows(t["name"])
        ]

    def tool_defs(self) -> list[dict[str, Any]]:
        """全部工具定义（**含** ``policy`` 键）· All raw tool definitions, policies included.

        ⚠️ 与 :meth:`get_schemas` 的区别：schemas 是**给模型看的**（只留
        ``name`` / ``description`` / ``input_schema``，已剥掉内部键），这里是
        **判据用的** —— 防漂移守卫 :func:`shepherd.tools.tool_policy.validate`
        吃的就是它（它要同时看见 ``input_schema`` 的 ``enum`` 与 ``policy``）。

        ⚠️ 与 :meth:`get_schemas` 的另一处区别：这里**不受策略过滤** —— 守卫要查的
        正是「被策略挡在外面的那些工具有没有声明」，过滤后查就等于没查。
        """
        return [dict(t) for t in self._tools.values()]

    def unknown_tool_message(self, name: str) -> str:
        """Build the model-facing reply for a **not registered** tool name.

        模型幻觉出工具名时框架**不抛异常、不死**：把「这个工具不存在」+
        「可用工具清单」+「行为指引」还给模型，让它在同一轮自我纠正。
        Never raises — the framework must survive model hallucination.

        Args:
            name: The (unregistered) tool name the model asked for.

        Returns:
            A multi-line error string naming *name*, listing every registered
            tool, optionally suggesting close matches, and telling the model
            not to guess names.
        """
        available = sorted(self._tools)

        lines = [f"Error: tool '{name}' is not registered."]
        if available:
            lines.append(
                f"Available tools ({len(available)}): " + ", ".join(available)
            )
        else:
            lines.append("No tools are registered in this session.")

        close = difflib.get_close_matches(
            name, available, n=_CLOSE_MATCH_LIMIT, cutoff=_CLOSE_MATCH_CUTOFF
        )
        if close:
            lines.append("Did you mean: " + ", ".join(f"'{c}'" for c in close) + "?")

        lines.append(
            f"Do not guess tool names and do not retry '{name}'. Call one of the "
            "available tools listed above — or, if none of them can do this, tell "
            "the user you cannot complete it with the tools you have."
        )
        return "\n".join(lines)

    def restrict_to(self, names: Sequence[str]) -> "ToolRegistry":
        """收窄为**工具白名单** · Narrow the registry to a name whitelist.

        用于按职责装配能力面（``core/kernel`` 的「工具白名单」维度）：**未列名 = 不可见**
        —— ``get_schemas`` / ``execute`` 都只看 ``_tools``，于是「本职责能碰哪些工具」
        在装配处一眼可读，而不是靠调用点自觉。

        名单里的名字**不要求**存在（多写一个不存在的名字只是不生效），理由同
        :meth:`shepherd.skills.loader.SkillLoader.restrict_to`。
        """
        keep = {str(n) for n in names}
        self._tools = {k: v for k, v in self._tools.items() if k in keep}
        return self

    async def execute(
        self,
        name: str,
        params: dict[str, Any],
        *,
        order_fence: Any = None,
    ) -> str:
        """Run a tool's handler and return its result string.

        If an ApprovalEngine is set, the tool call is gated by security approval.
        Audit events are recorded if an AuditLogger is available.

        An **unregistered** *name* is not an error the framework should die on
        (the name comes from the model, not from code): the call records an
        audit trail entry and returns a message naming the tool plus the list
        of registered tools, so the model can self-correct in the same turn.

        Args:
            name: The requested tool name (may be unregistered).
            params: Keyword arguments forwarded to the handler.

        Keyword Args:
            order_fence: 可选的模型顺序围栏对象（由核心调度器对并行组传入；
                独占调用 / 单调用 / 串行路径为 ``None`` ⇒ 老路径逐字不变）。
                协议（全部可 await）：``wait_pre()`` → ``finish_pre()`` →
                ``wait_post()`` → ``finish_post()`` / ``skip_post()``。
                **只有 handler 本体（dispatch + 工具主体）落在围栏之外**：
                前置门禁（未知工具/未知参数/策略/审批及其落痕）在 pre 段按模型
                顺序串行，post 段（审计 + 记录落痕）按模型顺序串行。
                见 docs/design/tool-call-scheduling.md。

        Returns:
            The string result from the tool's handler, an approval rejection
            message, or a "not registered" message listing the available tools.

        Raises:
            Nothing. Handler failures and unknown tool names are both reported
            as strings; this method never raises.
        """
        if order_fence is not None:
            await order_fence.wait_pre()
        try:
            resolved = await self._execute_pre(name, params)
        finally:
            if order_fence is not None:
                await order_fence.finish_pre()
        if resolved is not None:
            if order_fence is not None:
                await order_fence.skip_post()
            return resolved

        tool = self._tools[name]
        result, error_msg, duration_ms = await self._invoke_handler(name, tool, params)

        if order_fence is not None:
            await order_fence.wait_post()
        try:
            self._record_result(name, params, result, error_msg, duration_ms)
        finally:
            if order_fence is not None:
                await order_fence.finish_post()
        return result

    async def _execute_pre(self, name: str, params: dict[str, Any]) -> str | None:
        """前置门禁段（未知工具/未知参数/策略/审批）· Pre-handler gate.

        返回非 ``None`` 字符串 = 本调用在门禁段已有终态答复（未进入 handler）；
        返回 ``None`` = 放行，由 :meth:`_invoke_handler` 执行工具主体。

        从 :meth:`execute` 原样拆出（逐行保留顺序与文案）—— 拆出的目的只是让
        并行组调度器能在「门禁」与「工具主体」之间插顺序围栏。
        """
        if name not in self._tools:
            message = self.unknown_tool_message(name)
            print(
                f"[tool] ⚠️ unknown tool '{name}' — returning guidance, "
                "not failing the framework",
                file=sys.stderr,
                flush=True,
            )
            # 留痕：模型幻觉出的工具名也进审计（risk_level="unknown"，
            # approved=False —— 它从未被批准执行，因为根本没有可执行体）。
            if self._audit_logger:
                self._audit_logger.log_tool_call(
                    session_id=self._session_id,
                    tool_name=name,
                    params=params,
                    risk_level="unknown",
                    approved=False,
                    approved_by="not_registered",
                    duration_ms=0.0,
                    result_preview=message[:500],
                    error_msg=f"tool '{name}' not registered",
                )
            self._record(
                ToolCallRecord(
                    tool_name=name,
                    success=False,
                    error=f"tool '{name}' not registered",
                    result=message,
                    input=params,
                ),
                # **未执行**（模型幻觉出的名字，根本没有可执行体）
                outcome=_OUTCOME_UNKNOWN,
            )
            return message

        tool = self._tools[name]
        handler = tool["handler"]

        # ── 参数名先说清楚 · Unknown parameter NAMES are rejected up front ──
        # 位置：**已知工具分支之内、策略/审批之前** —— 参数名错了就是调用形状错，
        # 没必要走审批（更不该让模型以为"可能已经执行了"）。
        accepted, accepts_any = _accepted_params(handler)
        if not accepts_any:
            unknown = sorted(set(params) - accepted)
            if unknown:
                return (
                    f"❌ 工具 '{name}' 不支持这些参数：{', '.join(unknown)}"
                    f"（可用参数：{', '.join(sorted(accepted)) or '无'}）。"
                    "**本条未执行** —— 请按可用参数重发。"
                )

        # ── 工具策略拦截（docs/design/story-authority.md §6.2 · 汇总回合）─────────────────────
        # 🔴 位置在**已知工具分支之内、审批引擎之前**：
        #    · 之内 ⇒ 幻觉出的名字仍走「未注册」那条路（两件事不混）
        #    · 之前 ⇒ 收窄是**结构性**的，不依赖审批引擎在不在、怎么判
        # 被拦下的调用**不执行**，但**必须留痕**（审计 + ToolCallRecord + 日志）：
        # 静默拒绝会让模型以为做成了 —— 那是最坏的一类失败。
        #
        # 🔴 **两级判定**（P2.5 修订 A「按动作性质分，不是一刀切」）：
        #    ① 名字级：这条工具属于哪类动作（读 / 汇报 / 调度 / 执行）
        #    ② 调用级：**调度类**还要看参数 —— 必须绑定「已有的、自己拥有的 Story」
        #      （不带 story_id 的 send_message 对本体是放行的 ⇒ 那等于开新会话）
        if not self._policy_allows(name):
            return self._refuse_by_policy(name, params)
        _call_ok, _call_reason = self._policy_allows_call(name, params)
        if not _call_ok:
            return self._refuse_by_policy(name, params, reason=_call_reason)

        # Security approval check
        if self._approval_engine is not None:
            approved = await self._approval_engine.check(
                name, params, session_id=self._session_id
            )
            if not approved:
                msg = f"[Security] Tool '{name}' rejected by approval engine."
                if self._audit_logger:
                    self._audit_logger.log_tool_call(
                        session_id=self._session_id,
                        tool_name=name,
                        params=params,
                        risk_level="unknown",
                        approved=False,
                        approved_by="approval_engine",
                        result_preview=msg,
                    )
                return msg
        return None

    async def _invoke_handler(
        self, name: str, tool: dict[str, Any], params: dict[str, Any]
    ) -> tuple[str, str, float]:
        """执行 handler 本体（审批/审计之外的核心段）· Handler invocation.

        Returns:
            ``(result, error_msg, duration_ms)`` —— 异常与「返回值里带失败」都
            在这里归一成 ``error_msg``，与拆分前逐字一致。
        """
        handler = tool["handler"]

        # Execute the tool
        start = time.time()
        error_msg = ""
        try:
            result = await handler(**params)
        except Exception as exc:
            result = f"Error executing tool '{name}': {exc}"
            error_msg = str(exc)[:500]
            import traceback
            print(
                f"[tool] ❌ Error in '{name}': {exc}",
                file=sys.stderr, flush=True,
            )
            traceback.print_exc(file=sys.stderr)
        else:
            # ── 过渡期：handler 自己 return 的失败串也要记成失败 ──
            # 只认「异常」时，`return "Error: file not found"` / `return "❌ ..."`
            # 一律记 success=True ⇒ 审计、本轮工具摘要、PostLoopGuard 全部被骗。
            # 结构化 `ToolResult` 落地后删掉这一段（见 detect_failure_text 的注释）。
            error_msg = detect_failure_text(result)
            if error_msg:
                print(
                    f"[tool] ⚠️ '{name}' reported failure in its return value: "
                    f"{error_msg[:120]}",
                    file=sys.stderr, flush=True,
                )

        duration_ms = (time.time() - start) * 1000
        return result, error_msg, duration_ms

    def _record_result(
        self,
        name: str,
        params: dict[str, Any],
        result: str,
        error_msg: str,
        duration_ms: float,
    ) -> None:
        """审计 + 记录落痕（post 段）· Audit trail + ToolCallRecord.

        从 :meth:`execute` 原样拆出：并行组里这一段在 ``wait_post`` 围栏内
        按模型顺序串行执行（审计行顺序 = 模型顺序）。
        """
        # Audit logging
        if self._audit_logger:
            # 🔴 **风险等级 = 声明驱动**（工具 × 动作 · docs/design/tool-system.md §5.2）：
            #    真源在各工具定义的 ``"policy"`` 里（``risk`` 属性），与审批引擎
            #    （``security.approval._classify_tool``）读的是**同一处**声明 ——
            #    审计里看到的档位 = 审批据以决策的档位。
            #    判不出来 ⇒ "unknown"（**不是** "read_only"：不敢替它说「没风险」）。
            risk = tool_policy.audit_risk(name, params=params)
            approved_by = "no_engine"
            if self._approval_engine:
                approved_by = "auto" if risk == tool_policy.RISK_READ_ONLY else "approved"

            self._audit_logger.log_tool_call(
                session_id=self._session_id,
                tool_name=name,
                params=params,
                risk_level=risk,
                approved=True,
                approved_by=approved_by,
                duration_ms=duration_ms,
                result_preview=result[:500] if result else "",
                error_msg=error_msg,
            )

        # Accumulate tool call audit trail for PostLoopGuard
        # （同时喂**本轮工具摘要** —— 见 ``_record``：两条链**同源**，
        #   摘要取的就是这里那一条，不另造一份「模型自述」的调用清单）
        self._record(
            ToolCallRecord(
                tool_name=name,
                success=not error_msg,
                error=error_msg,
                result=result,
                input=params,
            ),
            outcome=_OUTCOME_OK if not error_msg else _OUTCOME_FAILED,
        )

