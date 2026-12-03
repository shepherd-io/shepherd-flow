"""指令注册表一致性守卫 · Command registry consistency guard.

Design: docs/design/gateway.md（⑥ 即时命令分流：``/`` 前缀指令由框架层直接响应，不进 Agent 循环）
Design: docs/design/i18n.md（用户可见文本走 locales；运行时单语言）

守护三件事 · Three contracts guarded here
----------------------------------------
① 注册表 -> /help：渲染出的清单**恰好**覆盖注册表里每条指令（中英各验一遍），
   且没有「回落成 key 名」的条目（回落 = 用户看到 ``commands.help.desc_x``）。
② 源码 -> 注册表：``src/shepherd/**`` 里任何 ``/xxx`` 指令判定字面量都必须是
   某条指令的**主名或别名**；反向（表里的主名/别名、源码里找不到判定）同样判红
   —— 登记了不存在的写法也是一种漂移。
③ 既有指令不回退：``/help`` 是**加法** —— 既有命令分支的判定形态逐字仍在，
   新分支带模块级开关（关掉即退回「没有 /help」的旧行为）。
④ 兼容别名走同一分支：``/验收``、``/accept``、``/完成``、``/done`` 四条仍落在
   **同一个验收分支**上（别名是注册表字段，不是第二次实现）。

run_feishu.py 模块级有重依赖（LLM / WS Client，import 会真起连接），
故沿用 AST 提取函数本体的测试模式。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd.gateway.commands import (
    COMMANDS,
    COMMAND_NAMES,
    GROUPS,
    HELP_ALIAS_KEY,
    HELP_FOOTER_KEY,
    HELP_HEADER_KEY,
    HELP_HUMAN_ONLY_KEY,
    group_key,
    render_help,
)
from shepherd.gateway.delivery import KIND_RESPONSE
from shepherd.locales import LocaleManager, flatten_keys

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
RUN_FEISHU = SRC / "shepherd/gateway/run_feishu.py"
TREE = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))


# ═══════════════════════════════════════════════════════════
# 扫描器：源码里的「指令判定字面量」· Command literals in dispatch
# ═══════════════════════════════════════════════════════════

#: 指令字面量形态：``/`` + 小写字母**或汉字**开头（``/`` 单独一个不算；
#: 路径如 ``/etc`` 由上下文过滤器排除）。
#: 汉字开头是必须的：``/验收``、``/完成`` 是真实的用户指令写法，只认 ``[a-z]``
#: 会让它们「在判定里、不在守卫视野里」（本次漏登记的根因之一）。实测扩到汉字后
#: 全 ``src/shepherd/**`` 只多出这两条，零误报。
_CMD_RE = re.compile(r"^/[a-z\u4e00-\u9fff][a-z0-9_\u4e00-\u9fff-]*$")

#: 判定上下文词根：被比较/被 startswith 的表达式里出现这些词根，才认为这条字面量是
#: 「消息文本 -> 指令」判定。没有这层过滤，``url.endswith("/to")``、``"/src"``
#: 这类路径字面量会被误当指令（实测假阳性 5 处）。
_CTX_HINTS = ("text", "cmd", "command", "body", "msg", "message", "word", "head", "token")

#: 赋值分支的**目标名**约束：赋值表只有在目标名含这些词根时才可能是「聊天指令表」。
#: 没有这层约束，任何 ``/xxx`` 形态的字符串集合都会被当成指令 —— 实测
#: ``web/server.py`` 的 ``PUBLIC_PATHS = {"/login", "/api/login", "/healthz", …}``
#: 被当成了两条未登记指令（HTTP 路由不是聊天指令，登记进 ``COMMANDS`` 会腐坏注册表语义）。
_ASSIGN_CMD_HINTS = ("COMMAND", "CMD")
#: 明确**不是**指令表的目标名词根（即便碰巧含 CMD 也排除，如 ``CMD_PATHS``）：
#: 路径 / 路由 / URL / 静态资源表描述的是 HTTP 面，与 ``/新话题`` 这类聊天指令无关。
_ASSIGN_NON_CMD_HINTS = ("PATH", "ROUTE", "URL", "STATIC")


def _target_names(node: ast.AST) -> list[str]:
    """赋值目标里的名字（含解包 / 下标 / 属性形态）· Names on the left-hand side."""
    names: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.append(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.append(sub.attr)
    return names


def _is_command_table_target(targets: list[ast.expr]) -> bool:
    """赋值目标名像「聊天指令表」吗 · Does the assignment target look like a command table?"""
    for target in targets:
        for name in _target_names(target):
            upper = name.upper()
            if not any(hint in upper for hint in _ASSIGN_CMD_HINTS):
                continue
            if any(hint in upper for hint in _ASSIGN_NON_CMD_HINTS):
                continue
            return True
    return False


def _literals(node: ast.AST) -> set[str]:
    """表达式里的字符串字面量（元组/列表/集合/字典均展开）· String literals in an expression."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: set[str] = set()
        for elt in node.elts:
            out |= _literals(elt)
        return out
    if isinstance(node, ast.Dict):
        out = set()
        for key in node.keys:
            if key is not None:
                out |= _literals(key)
        for val in node.values:
            out |= _literals(val)
        return out
    return set()


def _looks_like_message(node: ast.AST) -> bool:
    """被判定/被调用的表达式像「消息文本」吗 · Does this operand look like message text?"""
    return any(h in ast.unparse(node) for h in _CTX_HINTS)


def scan_command_literals(path: Path) -> dict[str, set[tuple[str, int]]]:
    """扫出 ``path`` 里的「指令判定字面量」· Scan dispatch literals in one module.

    源码里实际存在的三种判定形态，逐一覆盖：
      · 比较 ``x == "/cmd"`` / ``"/cmd" in (...)`` / ``!=`` -> ``ast.Compare``
      · 前缀 ``x.startswith("/cmd")`` / ``endswith``          -> ``ast.Call``（带消息词根过滤）
      · 常量 ``_XXX_COMMANDS = ("/cmd", ...)``                -> 赋值（目标名须像指令表，
        见 ``_is_command_table_target``；``PUBLIC_PATHS = {"/login"}`` 这类 HTTP 路由表**不算**）

    换了形态的判据（如把命令表做成 ``{"new": handler}``）不会被本扫描器认出来，
    但那时**注册表里的名字在源码里就找不到判定** -> 反向断言照样报红（不静默漏掉）。
    返回 ``{字面量: {(仓库相对路径, 行号), ...}}``。
    """
    try:
        rel = str(path.relative_to(REPO))
    except ValueError:  # 临时探针文件（测试用，不在仓库内）→ 原样回显路径
        rel = str(path)
    found: dict[str, set[tuple[str, int]]] = {}

    def _note(lit: str, lineno: int) -> None:
        if _CMD_RE.match(lit):
            found.setdefault(lit, set()).add((rel, lineno))

    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Compare):
            right = node.comparators[0] if node.comparators else None
            if right is None or not any(
                isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for op in node.ops
            ):
                continue
            if _looks_like_message(node.left):
                for lit in _literals(right):
                    _note(lit, node.lineno)
            if _looks_like_message(right):
                for lit in _literals(node.left):
                    _note(lit, node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("startswith", "endswith")
            and node.args
            and _looks_like_message(node.func.value)
        ):
            for lit in _literals(node.args[0]):
                _note(lit, node.lineno)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets.extend(node.targets)
            else:
                targets.append(node.target)
            if not _is_command_table_target(targets):
                continue
            for lit in _literals(node.value):
                _note(lit, node.lineno)
    return found


def _scan_all() -> dict[str, set[tuple[str, int]]]:
    """扫全 ``src/shepherd/**``（新命令无论加在哪个模块都逃不掉）."""
    found: dict[str, set[tuple[str, int]]] = {}
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for lit, sites in scan_command_literals(path).items():
            found.setdefault(lit, set()).update(sites)
    return found


# ═══════════════════════════════════════════════════════════
# ② 源码 <-> 注册表（守卫主体）· Source <-> registry
# ═══════════════════════════════════════════════════════════

def _registered_literals() -> set[str]:
    """注册表覆盖的全部判定字面量：主名 ∪ 别名 · Names the registry accounts for."""
    return set(COMMAND_NAMES) | {a for cmd in COMMANDS for a in cmd.aliases}


class TestSourceRegistryGuard:
    def test_every_dispatch_literal_is_registered(self):
        """新增 ``/xxx`` 分支（或别名）但不登记注册表 -> 这条必红.

        别名散落在判定分支里等于「用户能用、``/help`` 看不见、闸门取不到」，
        所以「主名或别名」都算登记，**都不算就算漏**。
        """
        found = _scan_all()
        unregistered = sorted(set(found) - _registered_literals())
        assert unregistered == [], (
            "源码里有未登记的指令判定（新增分支/别名必须同时登记 gateway/commands.py:COMMANDS）："
            f"{[(lit, sorted(found[lit])) for lit in unregistered]}"
        )

    def test_every_registered_literal_exists_in_source(self):
        """反向：注册表里的主名/别名、源码里找不到判定 -> 也红（登记了不存在的写法）."""
        found = _scan_all()
        missing = sorted(_registered_literals() - set(found))
        assert missing == [], f"注册表登记了源码里找不到判定的指令/别名：{missing}"

    def test_registry_count_matches_source_count(self):
        """注册表覆盖数（主名 + 别名）== 源码判定字面量数（卡上「条目数 vs 分支数」对照）."""
        found = _scan_all()
        covered = len(COMMAND_NAMES) + sum(len(cmd.aliases) for cmd in COMMANDS)
        assert len(found) == covered, (
            f"注册表主名 {len(COMMAND_NAMES)} + 别名 "
            f"{covered - len(COMMAND_NAMES)} = {covered} 条 / 源码判定 {len(found)} 条："
            f"仅源码={sorted(set(found) - _registered_literals())} "
            f"仅注册表={sorted(_registered_literals() - set(found))}"
        )

    def test_handler_points_at_where_the_literal_lives(self):
        """每条登记的 ``handler`` 必须指向真实文件，且该文件确实是判定所在文件
        （别名也查：别名和主名在同一个判定分支里）."""
        found = _scan_all()
        for cmd in COMMANDS:
            rel = cmd.handler.split(":", 1)[0]
            # handler 写「包内相对路径」（相对 src/shepherd/），扫描器给的是仓库相对路径
            assert (SRC / "shepherd" / rel).is_file(), f"{cmd.name}: handler 文件不存在 {rel}"
            repo_rel = f"src/shepherd/{rel}"
            for literal in (cmd.name, *cmd.aliases):
                files = {site[0] for site in found.get(literal, set())}
                assert repo_rel in files, (
                    f"{cmd.name}/{literal}: handler 写 {rel}，实际判定在 {sorted(files)}"
                )

    def test_existing_command_branches_are_byte_identical(self):
        """既有命令判定形态逐字仍在（``/help`` 只做加法，不得顺手改写既有分支）."""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        for needle in (
            '_INTERRUPT_COMMANDS = ("/stop", "/cancel")',
            'if text.strip() == "/restart":',
            'if text.strip() == "/new":',
            'if text.strip().startswith("/continue"):',
            'if text.strip().startswith("/archive"):',
            'if text.strip().startswith("/tools"):',
            'if text.strip() == "/homechannel":',
            # 验收分支：四条写法必须在**同一个** startswith 元组里（兼容别名不另起分支）
            '_accept_slash = _accept_text.startswith(("/验收", "/accept", "/完成", "/done"))',
        ):
            assert needle in src, f"既有命令判定被改动/删除：{needle}"

    def test_http_path_table_is_not_a_command_table(self, tmp_path):
        """回归（根因 B）：HTTP 路由表形态**不得**被计入指令判定.

        线上形态就是 ``web/server.py`` 的
        ``PUBLIC_PATHS = {"/login", "/api/login", "/api/setup", "/healthz", …}``
        —— 那是「免登录路径」，不是聊天指令。旧扫描器对**任意目标名**的赋值都展开，
        于是报「``/healthz``、``/login`` 未登记」，把人逼向「把路由塞进指令注册表」的错解。
        判据：路由表零命中，而**真正的指令表**（目标名含 COMMAND/CMD）照样命中。
        """
        probe = tmp_path / "guard_probe_paths.py"
        probe.write_text(
            "\n".join(
                [
                    'PUBLIC_PATHS = {"/login", "/api/login", "/healthz"}',
                    'ROUTES = ("/status",)',
                    'STATIC_URLS = {"/ui/app.css"}',
                    'CMD_PATHS = ("/misleading",)',
                    '_INTERRUPT_COMMANDS = ("/stop", "/cancel")',
                    "def dispatch(text):",
                    '    if text.strip() == "/help":',
                    "        return True",
                    "    return False",
                ]
            ),
            encoding="utf-8",
        )
        found = scan_command_literals(probe)
        assert set(found) == {"/stop", "/cancel", "/help"}, (
            "HTTP 路径/路由表被当成聊天指令了（或真指令表被漏掉）：" f"{sorted(found)}"
        )


# ═══════════════════════════════════════════════════════════
# ① 注册表 -> /help 渲染 · Registry -> /help
# ═══════════════════════════════════════════════════════════

class TestHelpRendering:
    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_help_lists_every_registered_command(self, lang):
        """``/help`` 清单恰好覆盖注册表：一条不漏、一条不多（中英各一遍）.

        一行一条：别名跟主名同行（``aliases`` 不得另起行，否则看起来是独立指令）。
        """
        t = LocaleManager(lang).t
        text = render_help(t)

        lines = [ln for ln in text.splitlines() if ln.startswith("- `")]
        assert len(lines) == len(COMMANDS), f"{lang}: 渲染 {len(lines)} 行 / 注册 {len(COMMANDS)} 条"

        for cmd in COMMANDS:
            assert f"- `{cmd.usage}`" in text, f"{lang}: 缺 {cmd.name} 行"
            line = next(ln for ln in lines if ln.startswith(f"- `{cmd.usage}`"))
            assert t(cmd.desc_key) in line, f"{lang}: {cmd.name} 行的说明不对：{line}"
            for alias in cmd.aliases:
                assert alias in line, f"{lang}: {cmd.name} 行没写别名 {alias}：{line}"
        for slug, _key in GROUPS:
            if any(c.group == slug for c in COMMANDS):
                assert t(group_key(slug)) in text, f"{lang}: 缺分组标题 {slug}"

        # 没有回落成 key 名（回落 = 用户在 /help 里看到 commands.help.desc_x）
        assert "commands.help" not in text, f"{lang}: /help 里漏出 locale key 名"

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_alias_command_listed_in_its_group(self, lang):
        """别名的可见性 + 归类：``/accept``、``/done`` 出现在**「需求」组**里那条上.

        「归类正确」= 与 ``/验收`` 同一行、且该行落在声明分组的段内
        （不是散在尾部、也不是掉到别的组）。
        """
        t = LocaleManager(lang).t
        accept = next(c for c in COMMANDS if c.aliases)
        blocks = render_help(t).split("\n\n")
        group_blocks = [b for b in blocks if b.startswith(t(group_key(accept.group)))]
        assert len(group_blocks) == 1, f"{lang}: 分组 {accept.group} 的段落数不是 1"
        group_lines = group_blocks[0].splitlines()
        line = next(ln for ln in group_lines if ln.startswith(f"- `{accept.usage}`"))
        for alias in ("/accept", "/done"):
            assert alias in line, f"{lang}: 别名 {alias} 不在 /验收 那一行：{line}"
        # 同一行之外不得再出现（不另起行 = 不像独立指令）
        assert sum(1 for ln in group_lines if "/accept" in ln) == 1

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_human_only_marker_rendered_per_flag(self, lang):
        """``needs_human`` 标注出现次数 == 表中标注条数（声明式字段真的被渲染）."""
        t = LocaleManager(lang).t
        text = render_help(t)
        assert text.count(t(HELP_HUMAN_ONLY_KEY)) == sum(1 for c in COMMANDS if c.needs_human)

    def test_header_and_footer_present(self):
        t = LocaleManager("zh").t
        text = render_help(t)
        assert text.startswith(t(HELP_HEADER_KEY, count=len(COMMANDS)))
        assert text.endswith(t(HELP_FOOTER_KEY))


# ═══════════════════════════════════════════════════════════
# 注册表自洽 + locales 条目对等 · Registry sanity & locale parity
# ═══════════════════════════════════════════════════════════

class TestRegistryIntegrity:
    def test_names_unique_and_wellformed(self):
        assert len(set(COMMAND_NAMES)) == len(COMMAND_NAMES), "指令名必须唯一"
        for cmd in COMMANDS:
            assert cmd.name.startswith("/") and _CMD_RE.match(cmd.name), cmd.name
            assert cmd.usage.startswith(cmd.name), f"{cmd.name}: usage 必须以指令名开头"
            assert cmd.desc_key.startswith("commands.help.desc_"), cmd.desc_key
            group_key(cmd.group)  # 未知分组 -> KeyError

    def test_aliases_wellformed_and_globally_unique(self):
        """别名必须是合法 ``/xxx``，且主名 ∪ 别名全局唯一（同一个写法不得归属两条）."""
        owner: dict[str, str] = {}
        for cmd in COMMANDS:
            assert isinstance(cmd.aliases, tuple), f"{cmd.name}: aliases 必须是 tuple"
            for name in (cmd.name, *cmd.aliases):
                assert name.startswith("/") and _CMD_RE.match(name), f"{cmd.name}: 非法写法 {name!r}"
                assert name not in owner, (
                    f"{name} 同时登记为 {owner.get(name)} 与 {cmd.name}（一个写法只能有一条归属）"
                )
                owner[name] = cmd.name

    def test_groups_have_entries_and_are_declared(self):
        declared = {slug for slug, _ in GROUPS}
        used = {c.group for c in COMMANDS}
        assert used == declared, (
            f"分组声明与使用不一致：未用={sorted(declared - used)} "
            f"未声明={sorted(used - declared)}"
        )

    def _help_keys(self, lang: str) -> set[str]:
        data = yaml.safe_load((REPO / f"locales/{lang}.yaml").read_text(encoding="utf-8")) or {}
        return {k for k in flatten_keys(data) if k.startswith("commands.help.")}

    def test_help_locale_keys_equal_in_zh_and_en(self):
        """``commands.help.*`` 条目对等（中英并轨，不多不少）."""
        zh, en = self._help_keys("zh"), self._help_keys("en")
        assert zh == en, f"仅 zh={sorted(zh - en)} 仅 en={sorted(en - zh)}"

    def test_help_locale_keys_cover_the_registry(self):
        """注册表用到的每个键都已在语言文件里声明（否则 /help 回落成 key 名）."""
        expected = (
            {HELP_HEADER_KEY, HELP_FOOTER_KEY, HELP_HUMAN_ONLY_KEY, HELP_ALIAS_KEY}
            | {key for _, key in GROUPS}
            | {c.desc_key for c in COMMANDS}
        )
        for lang in ("zh", "en"):
            declared = self._help_keys(lang)
            assert declared == expected, (
                f"{lang}: 缺={sorted(expected - declared)} 多余={sorted(declared - expected)}"
            )

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_help_keys_translate_in_both_languages(self, lang):
        """两份语言文件都能翻译出真文案（不是原样返回 key）."""
        lm = LocaleManager(lang)
        keys = [HELP_HEADER_KEY, HELP_FOOTER_KEY, HELP_HUMAN_ONLY_KEY, HELP_ALIAS_KEY,
                *(k for _, k in GROUPS)]
        keys += [c.desc_key for c in COMMANDS]
        for key in keys:
            assert lm.t(key) != key, f"{lang}: 缺 key {key}"


# ═══════════════════════════════════════════════════════════
# ③ 分支接线（AST 提取真函数跑）· Wiring, driven through the real branch
# ═══════════════════════════════════════════════════════════

def _load_process_message(extra_ns: dict) -> Callable[..., None]:
    """AST 提取真 ``_process_message``（run_feishu 模块级重依赖不拉起）."""
    fn = next(
        (
            n
            for n in TREE.body
            if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
        ),
        None,
    )
    assert fn is not None, "_process_message 不在 run_feishu.py"
    module = ast.Module(body=[fn], type_ignores=[])
    # ``_process_message`` 本体用到的模块级名字要显式喂进来（这里是 AST 提取，
    # 不 import run_feishu 的模块作用域）：``re`` 用于 /验收 的 fullmatch 判定。
    ns: dict = {"print": print, "re": re, **extra_ns}
    exec(compile(module, "<rf:_process_message>", "exec"), ns)
    return ns["_process_message"]


def _raw(text: str) -> dict:
    return {"event": {"message": {"content": text, "message_type": "text"}}}


_SENDER = {"sender_id": {"open_id": "ou_fake_operator"}}


def _base_ns(lang: str, sent: list, **over: object) -> dict:
    ns: dict = {
        "_feishu_extract_text": lambda content, msg_type, mentions: content,
        "_feishu_build_mentions_map": lambda event: {},
        "_render_help": render_help,
        "KIND_RESPONSE": KIND_RESPONSE,
        "_deliver_out": lambda chat_id, text, **kw: sent.append((chat_id, text, kw)),
        "_mark_processed": lambda message_id: None,
        "reporter": SimpleNamespace(locales=LocaleManager(lang)),
    }
    ns.update(over)
    return ns


class TestHelpBranchWiring:
    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_help_replies_with_registry_listing(self, lang):
        """发 ``/help`` -> 真分支投出一条消息，正文 == 注册表渲染结果."""
        sent: list = []
        fn = _load_process_message(_base_ns(lang, sent, _HELP_COMMAND_ENABLED=True))
        fn(_raw("/help"), "mid-1", "chat-1", _SENDER)

        assert len(sent) == 1, f"应恰好投递 1 条，实际 {len(sent)}"
        chat_id, text, kw = sent[0]
        assert chat_id == "chat-1"
        assert kw.get("kind") == KIND_RESPONSE
        assert text == render_help(LocaleManager(lang).t)
        for cmd in COMMANDS:
            assert cmd.name in text

    def test_toggle_off_falls_through_to_pipeline(self):
        """开关关掉 -> ``/help`` 不再是命令（落到 Flow Enforcer 那条老路径），零出站."""
        sent: list = []

        class _ReachedPipeline(Exception):
            pass

        def _boom(text: str):
            raise _ReachedPipeline("到了 Flow Enforcer")

        ns = _base_ns(
            "zh",
            sent,
            _HELP_COMMAND_ENABLED=False,
            enforcer=SimpleNamespace(scan_with_manifest=_boom),
        )
        fn = _load_process_message(ns)
        with pytest.raises(_ReachedPipeline):
            fn(_raw("/help"), "mid-2", "chat-1", _SENDER)
        assert sent == [], "关掉开关后不得再投 /help 清单"

    def test_help_branch_does_not_match_other_commands(self):
        """``/help`` 只认整条消息（``/helpme`` / 带参不劫持）—— 落到老路径，零出站."""
        sent: list = []

        class _ReachedPipeline(Exception):
            pass

        def _boom(text: str):
            raise _ReachedPipeline("到了 Flow Enforcer")

        fn = _load_process_message(
            _base_ns(
                "zh",
                sent,
                _HELP_COMMAND_ENABLED=True,
                enforcer=SimpleNamespace(scan_with_manifest=_boom),
            )
        )
        for text in ("/helpme", "/help now", "/helm"):
            with pytest.raises(_ReachedPipeline):
                fn(_raw(text), f"mid-{text}", "chat-1", _SENDER)
        assert sent == []


# ═══════════════════════════════════════════════════════════
# ④ 兼容别名共享同一分支 · Aliases share one branch
# ═══════════════════════════════════════════════════════════

class TestAcceptBranchWiring:
    """``/验收``、``/accept``、``/完成``、``/done`` 真跑一遍 ``_process_message``.

    断言的是**行为**（同一条分支、同一种投递），不是「源码里写了这四串」——
    后者只是 ``test_existing_command_branches_are_byte_identical`` 的表层护栏。
    """

    @staticmethod
    def _fn(sent: list):
        ns = _base_ns(
            "zh",
            sent,
            _get_session_story=lambda chat_id, user_id: "story-focus",
            _open_acceptance_card=lambda chat_id, user_id, story_id: f"CARD:{story_id}",
        )
        return _load_process_message(ns)

    @pytest.fixture(autouse=True)
    def _no_identity_ledger(self, monkeypatch):
        """身份链走旧行为：不铸号、不碰账本（测试不得写 ``$SHEPHERD_HOME``）."""
        monkeypatch.setenv("SHEPHERD_IDENTITY_LEGACY_FEISHU", "1")

    @pytest.mark.parametrize("spelling", ["/验收", "/accept", "/完成", "/done"])
    def test_four_spellings_send_the_acceptance_card(self, spelling):
        sent: list = []
        self._fn(sent)(_raw(f"{spelling} story-abc"), f"mid-{spelling}", "chat-1", _SENDER)
        assert sent == [("chat-1", "CARD:story-abc", {"kind": KIND_RESPONSE})], sent

    @pytest.mark.parametrize("spelling", ["/验收", "/accept", "/完成", "/done"])
    def test_four_spellings_fall_back_to_session_focus(self, spelling):
        """不带参数时四条写法一律取会话焦点（同一条分支，同一份回落逻辑）."""
        sent: list = []
        self._fn(sent)(_raw(spelling), f"mid-focus-{spelling}", "chat-1", _SENDER)
        assert sent == [("chat-1", "CARD:story-focus", {"kind": KIND_RESPONSE})], sent

    def test_plain_word_still_accepted(self):
        """裸词「验收」（无斜杠）仍是同一件事 —— 注册表只登记 ``/`` 形态，兼容不倒."""
        sent: list = []
        self._fn(sent)(_raw("验收 story-abc"), "mid-plain", "chat-1", _SENDER)
        assert sent == [("chat-1", "CARD:story-abc", {"kind": KIND_RESPONSE})], sent
