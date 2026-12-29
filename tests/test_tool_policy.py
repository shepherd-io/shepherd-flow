"""动作级工具策略（工具 × 动作）· Per-action tool policy — the single judgement entry.

对应设计 ``docs/design/tool-system.md`` §5.2（策略粒度 = **工具 × 动作**）与
§3.4（合并工具是安全的，**前提是策略能看见动作**）。

本文件的判据分四组：

  ① **三态**：``allow`` / ``deny`` / ``approval`` 都能被**正确表达**（不是「只有允许」）
  ② **fail-closed**：没声明 ⇒ 拒 + **不静默**（报错）；判不出来 ⇒ 要审批
  ③ **动作级 / 二级动作粒度**：同一个工具里的不同动作**分档**（``process.kill``、
     ``story.owner.view`` vs ``.transfer``）—— 这正是本卡要治的病（粒度不够 ⇒ 静默放宽）
  ④ **防漂移守卫会咬人**：声明 ↔ 注册表**两个方向**都要报，且「人为造错」必须被检出

> 🔴 **判据口径（2026-10-08 修）**：守卫的真注册表读数必须在**干净子进程**里取 ——
>   声明表是**进程级全局 ＋ 导入期登记**，「这一场会话 import 过谁」决定表里有什么，
>   而 pytest 的收集期会把每个测试模块都 import 一遍。生产进程不会 import 未接线的
>   工具模块 ⇒ 本进程的读数会**假红**。口径实现见 ``tests/clean_registry_guard.py``。

> 🔴 为什么守卫判据单独一组：白名单曾写着 ``story_phase``（**文件名**）而注册名是
>    ``story_advance`` / ``story_complete`` ⇒ **静默失配**。把它变成通用守卫之后，
>    「守卫本身不咬人」也必须可断言 —— 否则下一次漂移照样静默。
"""

from __future__ import annotations

import contextlib
import importlib

import pytest

from clean_registry_guard import run_clean_guard
from shepherd.tools import registry as registry_module
from shepherd.tools import tool_policy as TP

# 读动作 / 写动作 / 要人点头 —— 用**真工具**的真声明验三态（不是造一个平行世界）
ALLOW_DECL = ("read_file", {})
APPROVAL_DECL = ("story_delete", {"story_id": "story-x"})
DENY_DECL = ("terminal", {"command": "ls"})          # 非汇总回合应放行；汇总回合拒


# ══════════════════════════════════════════════════════════════════════
# 夹具 · Fixtures
# ══════════════════════════════════════════════════════════════════════


@contextlib.contextmanager
def _live_registry():
    """装配带全部内置工具的注册表 · The assembled built-in registry."""
    loop = importlib.import_module("shepherd.core.loop")
    yield loop.build_registry()


@pytest.fixture
def fake_declarations():
    """注入假声明后**逐字复位** · Snapshot / restore the declaration table.

    ⚠️ 为什么需要：声明表是**模块级 + 导入期登记**的（``declare()`` 在工具模块
    import 时就把自己写进去）。测试往里塞假工具之后如果不还回去，就会污染**整场**
    会话（其它用例会看见一个不存在的「本轮可用工具」）。

    ⚠️ 与 ``clear_declarations()`` 的区别：那个是**清空**，而 ``_ensure_loaded``
    只会补装一次（``_LOAD_ATTEMPTED``）⇒ 清空后**再也装不回来**，全场 fail-closed。
    """
    with TP._LOCK:  # noqa: SLF001 - 测试直接操作声明表：复位必须**逐字**，不接受近似
        snapshot = {name: dict(decl) for name, decl in TP._DECLARATIONS.items()}
    try:
        yield TP
    finally:
        with TP._LOCK:  # noqa: SLF001
            TP._DECLARATIONS.clear()
            TP._DECLARATIONS.update(snapshot)


# ══════════════════════════════════════════════════════════════════════
# ① 三态 · The three verdicts
# ══════════════════════════════════════════════════════════════════════


def test_allow_deny_and_approval_are_all_expressible():
    """🔴 判定的输出必须是**三态**，且三态都能真的被表达出来。

    用一个显式策略声明验：同一条入口吃「工具 + 动作」吐 ``allow`` / ``deny`` /
    ``approval`` —— 少任何一态都说明「策略只能表达放行或拒绝」，那就不叫审批。

    （三态分别挂在**既有审批工具**与真工具声明上；本卡不为此新造一套策略。）
    """
    assert TP.VERDICTS == (TP.ALLOW, TP.DENY, TP.APPROVAL)

    # allow：只读动作（常态）
    assert TP.decide(*ALLOW_DECL) == TP.ALLOW
    # deny：本轮不给（动作级 summary_turn=False）
    assert TP.decide(*DENY_DECL, summary_turn=True) == TP.DENY
    # approval：要人点头（P0 审批类工具）
    assert TP.decide(*APPROVAL_DECL) == TP.APPROVAL

    # `decide()` 只是 `judge()` 的投影 —— 归因必须一致（否则留痕与文案会打架）
    judged = TP.judge(*APPROVAL_DECL)
    assert judged.verdict == TP.decide(*APPROVAL_DECL)
    assert judged.approval in TP.APPROVAL_LEVELS
    assert judged.path == "story_delete"


def test_explicit_synthetic_declaration_can_express_all_three(fake_declarations):
    """显式声明的**最小样例**：三条声明分别表达三态（判据与工具名解耦）。

    存在的意义：证明三态是**声明驱动的**，不是「靠几个内置工具恰好凑出来的」——
    将来新增工具（``cron`` / ``story`` / 审批类）声明成什么样，判定就是什么样。
    """
    TP.declare(tool="t-read", sole={
        "risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ,
    })
    TP.declare(tool="t-ask", sole={
        "risk": TP.RISK_DANGEROUS, "approval": "P0",
        "summary_turn": False, "class": TP.CLASS_EXECUTE,
    })
    TP.declare(tool="t-blocked", sole={
        "risk": TP.RISK_SAFE_WRITE, "summary_turn": False, "class": TP.CLASS_EXECUTE,
    })

    assert TP.decide("t-read") == TP.ALLOW
    assert TP.decide("t-read", summary_turn=True) == TP.ALLOW
    assert TP.decide("t-ask") == TP.APPROVAL
    assert TP.decide("t-blocked") == TP.ALLOW          # 常态：放行
    assert TP.decide("t-blocked", summary_turn=True) == TP.DENY   # 本轮：不给


def test_declaration_shape_is_validated_at_import_time():
    """声明写错 ⇒ **导入期就炸**（策略写错而静默生效 = 这里最坏的失败方向）。"""
    with pytest.raises(ValueError):
        TP.declare(tool="t-bad", sole={"risk": "totally-made-up", "summary_turn": True})  # 不认识的风险
    with pytest.raises(ValueError):
        TP.declare(tool="t-bad", sole={"risk": TP.RISK_READ_ONLY})               # 缺 summary_turn
    with pytest.raises(ValueError):
        TP.declare(tool="t-bad", sole={
            "risk": TP.RISK_READ_ONLY, "summary_turn": True, "summary_typo": 1,   # 拼错的键
        })
    with pytest.raises(ValueError):
        TP.declare(tool="t-bad")                                                 # 没有动作
    with pytest.raises(ValueError):
        TP.declare(tool="t-bad", sole={"risk": TP.RISK_READ_ONLY, "summary_turn": True},
                   actions={"a": {"risk": TP.RISK_READ_ONLY, "summary_turn": True}})


# ══════════════════════════════════════════════════════════════════════
# ② fail-closed · 没声明就拒，且绝不静默
# ══════════════════════════════════════════════════════════════════════


def test_undeclared_tool_is_denied_loudly(capsys):
    """没声明的工具 ⇒ ``deny`` **且大声报错**（静默拒绝/静默放行都是最坏方向）。"""
    assert TP.decide("no-such-tool-at-all") == TP.DENY
    decision = TP.judge("no-such-tool-at-all")
    assert decision.reason == TP.REASON_UNDECLARED_TOOL
    assert decision.denied() and not decision.allowed()

    err = capsys.readouterr().err
    assert "没有声明策略" in err and "fail-closed" in err, err


def test_undeclared_action_is_denied_loudly(capsys):
    """声明了工具但**动作**不认识 ⇒ ``deny`` + 报错（``story`` 没有 ``destroy`` 动作）。"""
    assert TP.decide("story", params={"action": "destroy"}) == TP.DENY
    decision = TP.judge("story", params={"action": "destroy"})
    assert decision.reason == TP.REASON_UNDECLARED_ACTION
    assert decision.path == "story.destroy"
    assert "没有声明" in capsys.readouterr().err


def test_unresolvable_action_is_denied_not_guessed():
    """多动作工具**没给动作** ⇒ 判不出来 ⇒ 拒（不许猜一个动作然后按它放行）。"""
    assert TP.decide("story") == TP.DENY
    assert TP.judge("story").reason == TP.REASON_TURN_UNRESOLVED
    # 二级动作同理：``owner`` 给了外层、没给内层 —— 走声明里的 default（load-bearing 默认值）
    assert TP.decide("story", params={"action": "owner"}, summary_turn=True) == TP.ALLOW


def test_approval_judgement_fails_closed_to_asking_a_human():
    """审批这条线上「不知道」必须落到**问人**，绝不能落到「不问」。"""
    assert TP.approval_required("no-such-tool-at-all") is True
    assert TP.approval_required("story_delete") is True
    assert TP.approval_required("read_file") is False
    # 未声明的动作 ⇒ 同样兜到「要审批」
    assert TP.approval_required("story", params={"action": "destroy"}) is True


def test_risk_of_an_undeclared_tool_is_unknown_not_read_only():
    """审计风险判不出来 ⇒ ``unknown``（**不是** ``read_only``：不敢替它说「没风险」）。"""
    assert TP.audit_risk("no-such-tool-at-all") == "unknown"
    assert TP.audit_risk("read_file") == TP.RISK_READ_ONLY


def test_risk_values_match_the_approval_engine_enum():
    """两处取值必须**逐字一致**（工具层用字符串常量、审批层用枚举 ⇒ 有漂移风险）。"""
    from shepherd.security.approval import RiskLevel

    assert {level.value for level in RiskLevel} == set(TP.RISK_VALUES)


# ══════════════════════════════════════════════════════════════════════
# ③ 动作级 / 二级动作粒度 · Granularity down to the action
# ══════════════════════════════════════════════════════════════════════


def test_process_five_actions_have_different_risk_but_no_approval():
    """``process`` 五动作**风险不同档**，但**都不需要人类审批**（裁定记录：2026-09-27）。

    这正是「工具 × 动作」的样板：``kill`` 是破坏性（``dangerous``），
    ``list/poll/log/wait`` 是只读；但范围已被限定为「只能操作自己创建的进程」，
    所以审批**只留在终端侧**（命令级闸门 ``self_guard``），工具侧不重复拦。

    ⚠️ 同时钉住「五动作都不许在汇总回合里出现」—— 收窄回合的活是收敛 + 汇报，
       不是管进程。
    """
    expected = {
        "list": TP.RISK_READ_ONLY, "poll": TP.RISK_READ_ONLY,
        "log": TP.RISK_READ_ONLY, "wait": TP.RISK_READ_ONLY,
        "kill": TP.RISK_DANGEROUS,
    }
    for action, risk in expected.items():
        params = {"action": action}
        assert TP.declared_risk("process", params=params) == risk, action
        assert TP.approval_required("process", params=params) is False, action
        assert TP.summary_turn_allows("process", params=params) is False, action
        assert TP.decide("process", params=params) == TP.ALLOW, action
        assert TP.decide("process", params=params, summary_turn=True) == TP.DENY, action

    # 名字级问法必须**也**是「不给」（五个动作无一可用 ⇒ 整条工具不可见）
    assert TP.summary_turn_allows_any("process") is False


def test_sub_action_granularity_view_is_read_but_transfer_is_not():
    """**二级动作**必须分开判：``story.owner.view``（读）vs ``.transfer``（写）。

    ⚠️ 命名陷阱：``story.py`` 的 ``owner_handler`` 第一个参数**也叫** ``action``
    （取 ``view`` / ``transfer``），与外层工具级 ``action`` 同名不同义 ——
    声明要覆盖的是**内层** ``owner_action`` 的取值，只按外层 ``owner`` 判
    ⇒ ``transfer`` 会被**静默放行**（改归属是写动作）。
    """
    view = {"action": "owner", "owner_action": "view"}
    transfer = {"action": "owner", "owner_action": "transfer"}

    assert TP.decide("story", params=view) == TP.ALLOW
    assert TP.decide("story", params=view, summary_turn=True) == TP.ALLOW
    assert TP.decide("story", params=transfer) == TP.ALLOW
    assert TP.decide("story", params=transfer, summary_turn=True) == TP.DENY

    # 归因必须**看得出**是哪条二级动作（否则回话说不清为什么被拒）
    assert TP.judge("story", params=transfer, summary_turn=True).path == "story.owner.transfer"
    assert TP.declared_risk("story", params=view) == TP.RISK_READ_ONLY
    assert TP.declared_risk("story", params=transfer) == TP.RISK_RISKY_WRITE


def test_merged_tools_split_read_from_write_within_one_name():
    """合并工具里「读」「写」必须分档 —— 粒度不够就是**静默放宽**。

    ``skill``（view / list 是读 · create / patch / archive 是**发布**到共享 L2）
    与 ``story_flow``（advance / complete 可调度 · progress 改任务状态）是两例。

    ⚠️ 本轮给不给（``summary_turn``）与「是什么档」（``risk`` / ``class``）是**两件事**：
       ``skill`` 的五个动作**本轮一律不给**（保守口径，本卡不改 —— 要放开「读技能」另开卡），
       但「读」与「发布」的**档位**仍然分开声明 —— 将来要放开读的时候，
       改的是一处声明（读动作的 ``summary_turn``），而不是把整条 ``skill`` 一起放开。
    """
    for action in ("view", "list"):
        assert TP.declared_risk("skill", params={"action": action}) == TP.RISK_READ_ONLY
        assert TP.decide("skill", params={"action": action}, summary_turn=True) == TP.DENY
    for action in ("create", "patch", "archive"):
        assert TP.declared_risk("skill", params={"action": action}) == TP.RISK_RISKY_WRITE
        assert TP.decide("skill", params={"action": action}, summary_turn=True) == TP.DENY
        assert TP.decide("skill", params={"action": action}) == TP.ALLOW  # 常态不受限

    assert TP.decide("story_flow", params={"action": "progress"}, summary_turn=True) == TP.DENY
    for action in ("advance", "complete"):
        decision = TP.judge("story_flow", params={"action": action}, summary_turn=True)
        # 动作级放行，但**挂**了调用级规则（绑定自有 Story）—— 规则不满足才拒
        assert decision.summary_turn is True
        assert TP.declared_actions("story_flow")[f"story_flow.{action}"]["turn_rules"] == (
            "dispatch_binding",
        )


def test_name_level_category_answers_the_turns_role_not_a_vague_hint():
    """名字级问法的归因 = **这条工具在本轮里的角色**（拒绝文案据此说清为什么）。

    ``story_flow`` 本轮放行的是 advance / complete（调度）⇒ 名字级判据答案是
    ``dispatch``；若反过来先答工具级 ``hint``（``report-or-dispatch``），
    回给模型的「你这条属于哪类动作」就模糊了 —— 模型据此改道的方向也会跟着模糊。
    """
    assert TP.tool_category("story_flow") == TP.CLASS_DISPATCH
    assert TP.tool_category("story_flow", params={"action": "advance"}) == TP.CLASS_DISPATCH
    # 被禁的动作走**具体归因**（比笼统类名更能让模型改道）
    assert TP.tool_category("story_flow", params={"action": "progress"}) == "report-or-dispatch"
    # 整条收窄的工具：全部动作都不可用 ⇒ 只能答工具级归因
    assert TP.tool_category("skill") == "read-or-publish-skill"
    assert TP.tool_category("no-such-tool") == "narrowed"


# ══════════════════════════════════════════════════════════════════════
# ④ 防漂移守卫 · The drift guard（必须会咬人）
# ══════════════════════════════════════════════════════════════════════


def test_guard_is_clean_on_the_real_registry():
    """真实注册表：声明与工具定义**两个方向**都不漂移 —— 在**干净子进程**里评估。

    🔴 为什么不能在**本进程**里断言（口径修复 · 2026-10-08）：声明表是**进程级全局**，
    工具模块一被 import 就把自己登记进去。于是本进程的读数只说明「这一场会话
    import 过谁」——``tests/test_remember_tool.py`` 被收集时，``remember``
    （**生产进程从不 import** 的模块：它在 ``src/`` 内零调用点）就进了表，
    守卫随即报「声明存在，但注册表里没有这个工具」。那种红是**测试口径**造的，
    且会把真漂移淹在里面。

    ⇒ 口径 ＝ **与生产同构**：新进程里只 import 装配路径上的模块
    （``shepherd.core.loop`` ＋ ``tool_policy`` ＋ ``flow.summary_mode``），
    在**里面**装配真注册表再跑守卫（``tests/clean_registry_guard.py``）。
    """
    report = run_clean_guard()

    assert report.remember_imported is False, (
        "探针口径不干净：子进程里 import 了未接线的工具模块（读数不作数）"
    )
    assert report.n_tools > 0
    assert report.validate == [], f"守卫在干净进程里发现漂移: {report.validate}"
    assert report.declared_not_registered == [], report.declared_not_registered
    # schemas 是**策略过滤后**的投影：收窄掉的工具仍在注册表里，不该算幽灵名
    assert report.n_schemas <= report.n_tools


def test_guard_bites_when_an_action_is_declared_but_not_registered(fake_declarations):
    """**人为造错 ①**：声明里出现 schema 里没有的动作名 ⇒ 必须被检出。"""
    tool_def = {
        "name": "t-drift-extra",
        "input_schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["a", "b"]},
        }},
        "policy": TP.declare(tool="t-drift-extra", action_param="action", actions={
            "a": {"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
            "b": {"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
            "ghost": {"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
        }),
    }
    problems = TP.validate([tool_def])
    assert any("ghost" in p and "未注册" in p for p in problems), problems


def test_guard_bites_when_an_action_is_registered_but_not_declared(fake_declarations):
    """**人为造错 ②**：schema 里新增了动作但没声明 ⇒ 必须被检出（同增同减）。"""
    tool_def = {
        "name": "t-drift-missing",
        "input_schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["a", "b", "brand-new"]},
        }},
        "policy": TP.declare(tool="t-drift-missing", action_param="action", actions={
            "a": {"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
            "b": {"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
        }),
    }
    problems = TP.validate([tool_def])
    assert any("brand-new" in p and "没有声明" in p for p in problems), problems


def test_guard_bites_when_a_tool_has_no_declaration(fake_declarations):
    """**人为造错 ③**：工具没有 ``policy`` 键 ⇒ 必须被检出（它的调用会被 fail-closed）。"""
    tool_def = {
        "name": "t-drift-nopolicy",
        "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}},
    }
    problems = TP.validate([tool_def])
    assert any("t-drift-nopolicy" in p and "没有声明策略" in p for p in problems), problems


def test_guard_bites_when_a_declaration_has_no_registry_entry(fake_declarations):
    """**人为造错 ④**（反方向）：声明存在但注册表里没有这个工具 ⇒ 必须被检出。"""
    fake_declarations.declare(tool="t-drift-phantom", sole={
        "risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ,
    })
    problems = TP.validate([])   # 空注册表 ⇒ 所有声明都是幽灵
    assert any("t-drift-phantom" in p and "注册表里没有" in p for p in problems), problems


def test_guard_bites_when_sub_action_default_disagrees_with_the_schema(fake_declarations):
    """**人为造错 ⑤**：二级动作的 ``default`` 与 schema 不一致 ⇒ 静默判错动作。

    判据与实现各写一份默认值，差一个字符就是「同一句话被当成两个动作」。
    """
    tool_def = {
        "name": "t-drift-default",
        "input_schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["owner"]},
            "owner_action": {"type": "string", "enum": ["view", "transfer"], "default": "view"},
        }},
        "policy": TP.declare(
            tool="t-drift-default", action_param="action",
            actions={"owner": {"risk": TP.RISK_RISKY_WRITE, "summary_turn": False,
                               "class": TP.CLASS_EXECUTE}},
            sub_actions={"owner": {"action_param": "owner_action", "default": "transfer",
                                   "actions": {
                                       "view": {"risk": TP.RISK_READ_ONLY,
                                                "summary_turn": True, "class": TP.CLASS_READ},
                                       "transfer": {"risk": TP.RISK_RISKY_WRITE,
                                                    "summary_turn": False,
                                                    "class": TP.CLASS_EXECUTE},
                                   }}},
        ),
    }
    problems = TP.validate([tool_def])
    assert any("二级动作默认值" in p and "不一致" in p for p in problems), problems


def test_report_drift_shouts_but_never_raises(capsys):
    """守卫的**生产形态**：大声报（stderr），但**不抛** —— 一个漏声明的工具应当被拒，
    而不是让整个网关起不来。"""
    bad = [{"name": "t-loud", "input_schema": {"properties": {}}}]
    problems = TP.report_drift(bad)
    assert any("t-loud" in p for p in problems), problems

    err = capsys.readouterr().err
    assert "策略声明漂移" in err, err

    # 真注册表上跑 ⇒ 一处违规都没有、且**一个字节都没报**（同一套守卫，两个方向都查）。
    #   与上一条同一口径：在**干净子进程**里评估（本进程的表可能被别的测试模块污染）。
    report = run_clean_guard()
    assert report.report_drift == [], report.report_drift
    assert report.report_drift_stderr == "", report.report_drift_stderr
    # 装配路径（``core.loop._build_registry`` ⇒ report_drift）同样一声不吭
    assert report.stderr == "", report.stderr


def test_declarations_are_a_subset_of_the_registry_in_a_clean_process():
    """**B-3 防回归守卫**：干净进程内 ``declarations() ⊆ build_registry()`` 的名字集。

    2026-10-08 的口径修复把这条从「靠收集顺序碰巧成立」变成**可断言的失败**：
    未接线的工具模块（声明了却没有任何 ``src/`` 调用点 ⇒ 永远不进注册表）
    一旦被 import，就会在**进程级全局声明表**里留下一个幽灵名字。生产进程不会
    import 它，所以幽灵只在测试口径里可见 —— 判据因此也必须落在**与生产同构的
    干净进程**里（否则「谁先 import」决定红绿）。

    判据分三面（都读同一个子进程读数）：
      ① ``validate`` 两个方向都干净
      ② ``declarations()`` 里没有注册表里不存在的名字（``declared_not_registered``）
      ③ 汇总回合的 ``allowlist_not_registered``（同一张表的另一个消费者）同样为空
    """
    report = run_clean_guard()

    assert report.validate == [], report.validate
    assert report.declared_not_registered == [], (
        f"声明表里有注册表里不存在的工具: {report.declared_not_registered}"
    )
    assert report.allowlist_not_registered == [], (
        f"汇总回合白名单里有不是真工具的名字: {report.allowlist_not_registered}"
    )
    assert report.n_declarations == report.n_tools, (
        "声明表与注册表必须同增同减（一处声明 = 一处注册）: "
        f"{report.n_declarations} 条声明 vs {report.n_tools} 个工具"
    )


def test_clean_guard_bites_on_a_planted_ghost():
    """**自证有效**：往干净口径里植入一条幽灵声明 ⇒ 守卫必须报出来。

    与 `test_module_level_skip_guard.py` 的「扫描器必须抓到一条真实违规」同一思路：
    没有这一条，「读数全绿」既可能是真干净，也可能是**判据空转**（探针根本没在看
    那张表）。植入物是**声明了却没有装配点注册**的工具名 —— `remember` 今后面临的
    正是这个形态。
    """
    ghost = "t-planted-ghost"

    planted = run_clean_guard(plant=ghost)
    assert ghost in planted.declared_not_registered, planted.declared_not_registered
    assert any(ghost in p for p in planted.validate), planted.validate
    assert any(ghost in p for p in planted.report_drift), planted.report_drift
    assert "策略声明漂移" in planted.report_drift_stderr, planted.report_drift_stderr
    # 植入只影响那一次子进程：默认口径照旧全绿（缓存读数，进程之间互不污染）
    clean = run_clean_guard()
    assert clean.declared_not_registered == [], clean.declared_not_registered


def test_the_guard_conclusion_does_not_depend_on_this_process_import_history(
    fake_declarations,
):
    """🔴 口径真的 hermetic：**人为在此进程造污染**，干净口径照旧为真。

    为什么必须钉这条：只把守卫搬进子进程、却不证明「本进程的 import 历史对它
    没有影响」，就无法排除「碰巧这一场会话顺序好」。本用例**主动**在本进程的
    声明表里登记一条装配点从不注册的声明 —— 先造出那条漂移，再断言干净口径
    **读数不变**（全绿）。

    ⚠️ 污染源 2026-12-04 换成了**合成声明**（``fake_declarations``，用完即还原）：
    历史上这里 import ``shepherd.tools.remember`` 当污染源，理由是「它在 src/ 内
    零调用点」。``remember`` 接线后（``capabilities.remember`` 授予 ⇒
    ``core/loop.py::_register_opt_in_tools`` 注册）已不再是「未接线的工具模块」，
    而它的声明标了 ``conditional=True``（按 Profile 授予，缺席基座注册表是设计）
    ⇒ 拿它当污染源，这条判据会变成「守卫该报却没报」的假红。判据本身要钉的是
    **口径 hermetic**，不依赖任何具体模块保持未接线。

    判据两侧都要贴：① 本进程确实被污染了（否则用例空转）；② 干净进程的口径里
    那条声明**根本不存在**。
    """
    ghost = "t-unwired-in-this-process"
    loop = importlib.import_module("shepherd.core.loop")
    fake_declarations.declare(tool=ghost, sole={
        "risk": TP.RISK_SAFE_WRITE, "summary_turn": False, "class": TP.CLASS_EXECUTE,
    })

    # ① 本进程：污染已在场 —— 同一张表上的读数确实变了
    assert ghost in TP.declarations(), "污染源没进来 ⇒ 这条判据是空转的"
    assert ghost not in {t["name"] for t in loop.build_registry().tool_defs()}
    assert any(ghost in p for p in TP.validate(loop.build_registry().tool_defs()))

    # ② 干净进程：与上面的 import 历史**无关**，照旧全绿
    report = run_clean_guard(fresh=True)
    assert report.remember_imported is False
    assert report.validate == [], report.validate
    assert report.declared_not_registered == [], report.declared_not_registered


def test_the_review_only_memory_tool_is_declared_conditional():
    """审查场景专属工具 ``memory``：声明必须带 ``conditional=True``。

    为什么：``gateway/run_feishu.py`` import ``review_agent`` ⇒ ``tools/memory.py``
    的模块级 ``declare()`` 在**每个网关进程**都会登记。而 ``memory`` 只挂在**审查**
    注册表上（``review_agent`` 直挂），主 Agent 的基座注册表里没有它 —— 那是设计
    （``docs/design/memory-write-channel.md`` §二），不是漂移。不标条件工具，守卫
    每次装配基座注册表都报一条「声明存在，但注册表里没有这个工具」（``_warn`` 无
    去重 ⇒ 同一条噪声反复刷屏，淹掉真问题）。

    判据两侧都钉：① 标记在场；② 跳过只对本工具生效（基座注册表里**确实**没有它，
    而 ``validate`` 对它一声不吭）；③ 它的动作声明仍然是真的（不是靠标记掩盖一条
    空声明）。
    """
    memory_tool = importlib.import_module("shepherd.tools.memory")

    decl = memory_tool.MEMORY_TOOL_DEF_TEMPLATE["policy"]
    assert decl.get("conditional") is True, "memory 的声明丢了 conditional 标记"

    # 声明仍在表里，且动作风险可判（标记不能是「声明压根没落地」的遮羞布）
    assert TP.declaration("memory") is not None
    assert TP.declared_risk("memory", "add") is not None

    loop = importlib.import_module("shepherd.core.loop")
    tool_defs = loop.build_registry().tool_defs()
    assert "memory" not in {t["name"] for t in tool_defs}, (
        "memory 是审查场景专属工具，不该进主 Agent 基座注册表"
        "（docs/design/memory-write-channel.md §3.2 归属锁定）"
    )
    problems = TP.validate(tool_defs)
    assert not [p for p in problems if p.startswith("memory:")], problems


def test_memory_search_is_declared_conditional_read_only():
    """``memory_search`` 与 ``session_search`` 同形：conditional + 只读 + 汇总回合给，基座里没有它。"""
    ms = importlib.import_module("shepherd.tools.memory_search")
    decl = ms.MEMORY_SEARCH_TOOL_DEF_TEMPLATE["policy"]

    assert decl.get("conditional") is True
    assert decl["actions"]["*"]["risk"] == "read_only"
    assert decl["actions"]["*"]["summary_turn"] is True

    loop = importlib.import_module("shepherd.core.loop")
    tool_defs = loop.build_registry().tool_defs()
    assert "memory_search" not in {t["name"] for t in tool_defs}
    problems = TP.validate(tool_defs)
    assert not [p for p in problems if p.startswith("memory_search:")], problems


def test_drift_guard_actually_runs_at_registry_assembly(monkeypatch):
    """守卫**真的接在生产装配路径上**（只在测试里跑 = 没跑）。

    ``core.loop._build_registry`` 装配完注册表后必须跑一遍守卫，并且吃的是
    **全量**工具定义（含 ``policy``、含被策略收窄掉的那些）。
    """
    seen: list[list] = []
    real = TP.report_drift

    def _spy(tool_defs):
        seen.append(list(tool_defs))
        return real(tool_defs)

    monkeypatch.setattr(TP, "report_drift", _spy)
    with _live_registry() as reg:
        assert seen, "装配注册表时没有跑防漂移守卫"
        assert all(t.get("policy") for t in seen[-1]), "守卫吃到的定义里没有 policy 键"
        assert len(seen[-1]) == len(reg.tool_defs())


# ══════════════════════════════════════════════════════════════════════
# ⑤ 四个消费者读**同一个**入口 · One entry, four consumers
# ══════════════════════════════════════════════════════════════════════


def test_the_handwritten_lists_are_gone():
    """三张手抄表整体撤掉（判据 + 文案归因都不再各写一份）。"""
    sm = importlib.import_module("shepherd.flow.summary_mode")

    for name in ("EXECUTION_TOOLS", "EXCLUDED_DESPITE_NAME", "_CATEGORY_HINTS"):
        assert not hasattr(sm, name), f"手抄表 {name} 还在"
    # 需要「名单」的地方现算（同一个入口的投影）
    assert sm.summary_allowed_tools() == TP.summary_allowed_tools()
    assert sm.execution_tools() == TP.execution_tools()
    assert sm.dispatch_tools() == TP.dispatch_tools()


def test_broadcast_visibility_is_derived_from_the_declarations():
    """播报可见性（``gateway.status.APPROVAL_TOOLS``）派生自动作级声明。"""
    status = importlib.import_module("shepherd.gateway.status")

    # status 的集合在 import 时算好；别名声明可能在其后才登记，
    # 因此只要求「status 是当前声明的子集」，不要求逐字相等。
    assert status.APPROVAL_TOOLS <= TP.approval_tools()
    # 「每一个动作都要人点头」才算进集合 ⇒ 混合工具（如 cron）不进来
    base = {"story_delete", "project_create", "story_archive"}
    assert base <= status.APPROVAL_TOOLS
    # issue_* 是 story_* 的别名（仅在装配过注册表的进程里登记）——
    # 允许它们随声明一起出现在集合里，但不能出现无关工具。
    assert status.APPROVAL_TOOLS <= base | {"issue_delete", "issue_archive"}
    assert "cron" not in status.APPROVAL_TOOLS


def test_approval_engine_reads_the_declaration(tmp_path):
    """审批引擎的风险档**读声明**（不再按工具名硬编码），且保留两条**按参数细化**。"""
    from shepherd.security.approval import ApprovalEngine, RiskLevel

    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"),
                            workspace=str(tmp_path / "ws"))

    assert engine._classify_tool("read_file", {}) == RiskLevel.READ_ONLY
    assert engine._classify_tool("process", {"action": "list"}) == RiskLevel.READ_ONLY
    assert engine._classify_tool("process", {"action": "kill"}) == RiskLevel.DANGEROUS
    assert engine._classify_tool("story_delete", {"story_id": "s"}) == RiskLevel.DANGEROUS
    # 两条动态细化仍在场：同一条工具，风险随参数走
    inside = tmp_path / "ws" / "a.txt"
    assert engine._classify_tool("write_file", {"path": str(inside)}) == RiskLevel.SAFE_WRITE
    assert engine._classify_tool("write_file", {"path": "/etc/passwd"}) == RiskLevel.RISKY_WRITE
    # 判不出来 ⇒ 保守兜底（与改动前逐字一致）
    assert engine._classify_tool("no-such-tool", {}) == RiskLevel.RISKY_WRITE


def test_registry_audit_risk_comes_from_the_same_declaration():
    """审计里看到的档位 = 审批据以决策的档位（同一处声明，两个消费者）。"""
    assert registry_module.tool_policy is TP
    assert TP.audit_risk("read_file") == TP.RISK_READ_ONLY
    assert TP.audit_risk("process", params={"action": "kill"}) == TP.RISK_DANGEROUS


# ======================================================================
# (5) 进程工具：处理自己的进程不免审批（口径 2026-09-29 · 设计 §5.2 定位）
# ======================================================================
#
# 判据来源（裁定记录 2026-09-29）：进程工具**只允许操作「智能体自己创建的进程」**；
# 对自己进程的处理（含 kill）**不需要人类审批** —— 它动的是**自己控制的东西**，
# 风险已经被「范围」限住。**审批只留在终端侧**（`self_guard` 的 kill 闸门），
# 因为那条路**没有范围限制**（同一 OS 用户下能杀别人的、框架的进程）。
#
# 反面同样重要：把 `process` **整个**塞进审批，会把 `list` / `poll` / `log` / `wait`
# 一起拖进去 —— 与「看进程不需审批」直接冲突。这就是「粒度必须是**工具 × 动作**」
# 的样板，也是本组判据要钉住的东西。


def test_no_process_action_requires_approval():
    """五个动作**一律**免审批：`kill` 破坏性但不问人；四个只读动作更不用说。"""
    assert TP.approval_required("process", "kill") is False
    for action in ("list", "poll", "log", "wait", "kill"):
        assert TP.approval_required("process", action) is False, action
        # 免审批档 = P2（仅审计、不阻塞）—— 不是 P0/P1（发卡等人）
        assert TP.approval_level("process", action) == TP.APPROVAL_FREE, action
    # 工具级投影：**不是每个动作都要审批** ⇒ 不进 `approval_tools()`（播报可见性）
    assert "process" not in TP.approval_tools()
    # 免审批 ≠ 低风险：风险档照旧是 dangerous（审计里看得见）—— 两者的依据不同
    assert TP.declared_risk("process", "kill") == TP.RISK_DANGEROUS


def test_process_tool_never_wires_the_approval_engine():
    """源码级守卫：`process` 这条路**不得**出现审批接线.

    口径一旦被「顺手加一句 approval_guard」改掉，判据会**静默**变成「要审批」——
    而这条路的正当用途（收掉自己起飞的进程）会当场卡住。守卫钉在源码上，
    与「调用点断言」同一思路：不是断言「函数存在」，而是断言**接线不存在**。
    """
    from pathlib import Path

    for name in ("process_tool.py", "proc_registry.py"):
        source = Path(TP.__file__).with_name(name).read_text(encoding="utf-8")
        for wiring in ("approval_guard", "set_approval_deps", "request_code_modify_approval"):
            assert wiring not in source, (
                f"{name} 出现了审批接线 {wiring!r}（口径：处理自己的进程免审批）"
            )
