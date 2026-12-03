"""网关指令注册表 · Gateway command registry (single source of truth).

Design: docs/design/gateway.md
Design: docs/design/i18n.md

为什么有这张表 · Why this table exists
------------------------------------
指令判定原先散落在 ``gateway/run_feishu.py`` 的 ``if text.strip() == "/xxx"``
分支里，「有哪些指令」没有权威来源 —— ``/help`` 只能靠人手抄，必然与实现漂移。
=> **本表是唯一真源**：``/help`` 正文由 :func:`render_help` 遍历本表生成，
   任何地方都不得再手写一份指令清单。

登记纪律 · Registration discipline
---------------------------------
新增一个 ``/xxx`` 分支 => **必须**同时在本表落一条。
``tests/test_command_registry.py`` 双向守卫（源码 <-> 本表）：
  · 源码里有、本表没有  -> 红（防「又散落一条」）
  · 本表有、源码里找不到 -> 红（防「登记了不存在的指令」）

别名也进本表 · Aliases live here too
-----------------------------------
兼容别名（``/accept``、``/done`` 之于 ``/验收``）曾经只写在判定分支的
``startswith((...))`` 元组里 —— 分支能用、``/help`` 看不见、将来的闸门
（「智能体不得代发」这类）取不到它们。=> 别名是 :attr:`Command.aliases`，
**同样受双向守卫约束**：判定里出现的每个 ``/xxx`` 都必须是某条的主名或别名。
``/help`` 渲染时别名跟在主名后面（标签文案在 locales，见 ``HELP_ALIAS_KEY``）。

文案边界 · Copy boundary
-----------------------
本表只存 ``desc_key``；中文/英文文案在 ``locales/zh.yaml`` + ``locales/en.yaml``
（key 集合必须对等 · ``python -m shepherd.locales check``）。
运行时单语言：中文用户看中文、英文用户看英文，同一条消息里不混排。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

__all__ = [
    "Command",
    "COMMANDS",
    "COMMAND_NAMES",
    "GROUPS",
    "HELP_HEADER_KEY",
    "HELP_FOOTER_KEY",
    "HELP_HUMAN_ONLY_KEY",
    "HELP_ALIAS_KEY",
    "group_key",
    "render_help",
]

#: ``/help`` 头/尾/「人类专属」/「别名」标注的语言键 · Locale keys for the help envelope.
HELP_HEADER_KEY = "commands.help.header"
HELP_FOOTER_KEY = "commands.help.footer"
HELP_HUMAN_ONLY_KEY = "commands.help.human_only"
HELP_ALIAS_KEY = "commands.help.alias"

#: 分组 · Groups, in render order: ``(slug, locale key)``.
#: 新增分组 => 同步加 ``commands.help.group_<slug>``（zh + en 都要）。
GROUPS: tuple[tuple[str, str], ...] = (
    ("general", "commands.help.group_general"),
    ("session", "commands.help.group_session"),
    ("story", "commands.help.group_story"),
    ("settings", "commands.help.group_settings"),
)


def group_key(slug: str) -> str:
    """分组 slug -> 语言键（未知 slug 抛 KeyError，避免渲染出无标题条目）."""
    for _slug, _key in GROUPS:
        if _slug == slug:
            return _key
    raise KeyError(f"unknown command group: {slug!r}")


@dataclass(frozen=True)
class Command:
    """一条网关指令 · One gateway command (registry entry).

    字段顺序（位置参数）· Field order (positional):
      ``name``        指令名（含前导斜杠，全局唯一）· command name, unique
      ``usage``       用法模板（参数形态，直接进 ``/help`` 行首）· usage template
      ``desc_key``    一句话说明的语言键（文案在 locales）· locale key
      ``group``       分组 slug（见 :data:`GROUPS`）· group slug
      ``needs_human`` **声明式**：人类专属（智能体不得代发）· human-only flag
      ``handler``     判定位置 ``包内相对路径:符号``（相对 ``src/shepherd/``，排查 + 守卫对齐）
      ``aliases``     兼容别名（同一分支的其他写法，含前导斜杠）· compatible aliases

    ``needs_human`` 只用于 ``/help`` 标注与后续闸门取用 —— 本次为纯加法，
    不在既有分支上加校验（既有指令的判定、文案、时序逐字不变）。
    ``aliases`` 是「判定里合法但不起新分支」的写法：它们**属于**本条指令
    （同一 handler、同一语义），因此不另起条目，但同样进守卫与 ``/help``。
    """

    name: str
    usage: str
    desc_key: str
    group: str
    needs_human: bool = False
    handler: str = ""
    aliases: tuple[str, ...] = ()


_FEISHU = "gateway/run_feishu.py"

#: 指令总表（唯一真源）· The one and only command table.
#: 新增一条 = ``/help`` 里多一行（按分组，组内按本表顺序）。
COMMANDS: tuple[Command, ...] = (
    Command("/help", "/help", "commands.help.desc_help", "general",
            handler=f"{_FEISHU}:_process_message"),
    Command("/new", "/new", "commands.help.desc_new", "session",
            handler=f"{_FEISHU}:_process_message"),
    Command("/restart", "/restart", "commands.help.desc_restart", "session",
            needs_human=True, handler=f"{_FEISHU}:_process_message"),
    Command("/stop", "/stop", "commands.help.desc_stop", "session",
            needs_human=True, handler=f"{_FEISHU}:_interrupt_reason"),
    Command("/cancel", "/cancel", "commands.help.desc_cancel", "session",
            needs_human=True, handler=f"{_FEISHU}:_interrupt_reason"),
    Command("/continue", "/continue [story_id]", "commands.help.desc_continue", "story",
            handler=f"{_FEISHU}:_process_message"),
    Command("/archive", "/archive [story_id]", "commands.help.desc_archive", "story",
            handler=f"{_FEISHU}:_process_message"),
    # 验收：弹出验收授权卡（不在聊天里直接改状态）。**人类专属** —— 验收结论必须
    # 由人在卡上落，智能体不得代发（「智能体不得代发」这条闸门正取本字段）。
    # `/完成`、`/done`、`/accept` 是同一分支的兼容别名 ⇒ 进 aliases，另起条目会让
    # `/help` 看起来是三条独立指令。别名同时受源码↔注册表双向守卫。
    Command("/验收", "/验收 [story_id]", "commands.help.desc_accept", "story",
            needs_human=True, handler=f"{_FEISHU}:_process_message",
            aliases=("/accept", "/完成", "/done")),
    Command("/tools", "/tools on|off", "commands.help.desc_tools", "settings",
            handler=f"{_FEISHU}:_process_message"),
    Command("/homechannel", "/homechannel", "commands.help.desc_homechannel", "settings",
            needs_human=True, handler=f"{_FEISHU}:_process_message"),
    # 会话风暴熔断的人工解除（P0 · 设计 §L2.5 兜底）：熔断**不自动过期**，
    # 解除是**人类动作** ⇒ 这条指令天然 needs_human（智能体没有这条路）。
    Command("/storm", "/storm [release <a> <b>]", "commands.help.desc_storm", "settings",
            needs_human=True, handler=f"{_FEISHU}:_process_message"),
)

#: 指令名元组（守卫/校验用，顺序同 :data:`COMMANDS`）· Command names tuple.
COMMAND_NAMES: tuple[str, ...] = tuple(c.name for c in COMMANDS)


def _command_line(t: Callable[..., str], cmd: Command) -> str:
    """渲染一行：``- `用法`（别名 …）— 说明（人类专属）`` · Render one /help line.

    别名紧跟在主名后面（同一个括号里、同一行）——不另起行，避免看起来是
    多条独立指令；括号/标签/分隔语序全部来自 locale（:data:`HELP_ALIAS_KEY`）。
    """
    line = f"- `{cmd.usage}`"
    if cmd.aliases:
        line = f"{line}{t(HELP_ALIAS_KEY, aliases=', '.join(cmd.aliases))}"
    line = f"{line} — {t(cmd.desc_key)}"
    if cmd.needs_human:
        line = f"{line} {t(HELP_HUMAN_ONLY_KEY)}"
    return line


def render_help(t: Callable[..., str]) -> str:
    """从注册表生成 ``/help`` 正文 · Render the /help body from the registry.

    ``t`` = ``LocaleManager.t``（运行时单语言，语言由调用方决定）。
    形态：头部 -> 每个非空分组一段（组名 + 一行一指令）-> 尾部，段间空行。
    **条目只来自** :data:`COMMANDS` —— 本函数不写任何指令名。
    """
    blocks = [t(HELP_HEADER_KEY, count=len(COMMANDS))]
    for slug, _key in GROUPS:
        entries = [c for c in COMMANDS if c.group == slug]
        if not entries:
            continue
        lines = [t(group_key(slug))]
        lines.extend(_command_line(t, c) for c in entries)
        blocks.append("\n".join(lines))
    blocks.append(t(HELP_FOOTER_KEY))
    return "\n\n".join(blocks)
