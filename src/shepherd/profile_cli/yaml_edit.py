"""``profile.yaml`` 的**文本级最小 diff** 编辑 · Text-level minimal-diff editing.

设计依据：``docs/design/configuration.md`` §2.4（写权限护栏）+ 写入面验收。

为什么不是 ``yaml.safe_dump`` 整篇重写
    整篇重写会丢注释、重排键序、把用户的空行与引号风格改掉 —— 一次「改一个数字」
    会产出一份几百行的 diff，评审再也看不出「到底改了什么」。本模块用
    ``yaml.compose()`` 拿到节点的 ``start_mark`` / ``end_mark``，只在**目标区间**做
    文本替换：注释、键序、缩进风格、其余字节全部原样。

拒绝而不是猜（本模块只做能证明安全的事）
    - 文件含 anchor / alias ⇒ 区间替换可能把共用节点改坏 ⇒ 拒绝
    - 多文档（``---`` 出现两次以上）⇒ 不知道改哪一篇 ⇒ 拒绝
    - 多行标量（block ``|`` / ``>`` / 跨行 plain）⇒ 区间边界含换行，替换会吃掉换行 ⇒ 拒绝
    - 多行 flow 集合（``[`` / ``{`` 跨行）⇒ 缩进推断不可靠 ⇒ 拒绝
    - 目标键重复出现 ⇒ 不知道改哪一个 ⇒ 拒绝
    - 目标当前是对象（mapping）⇒ 整体覆盖等于删掉一片配置 ⇒ 拒绝

写完之后**必须**回读校验：``yaml.safe_load(new_text)`` 与「旧文档 + 本次改动」逐值
相等，否则视为编辑失败（绝不把「看起来像对」的文本落盘）。

Design: docs/design/configuration.md
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import yaml

#: 新键插入时的缩进步长（与仓内 ``profile.yaml`` 风格一致）· Indent step.
INDENT = 2

_REFUSAL_HINT = "为保住注释与键序，本命令只做文本级区间替换；该文件请手工编辑 profile.yaml"


class EditRefused(ValueError):
    """拒绝编辑 · Refuse to edit (message 就是给用户看的原因与改法)."""


# ── 文档解析与安全检查 · Parse + safety checks ──────────────────────────


def parse_document(text: str) -> yaml.Node | None:
    """解析成节点树；不安全形态一律 :class:`EditRefused`。

    Returns:
        顶层节点；空文件 / 只有注释 ⇒ ``None``（调用方按「追加新块」处理）。
    """
    return _load_document(text, strict_nodes=True)


def _load_document(text: str, *, strict_nodes: bool) -> yaml.Node | None:
    """解析单文档 + 结构安全检查 · Parse one document with safety checks.

    ``strict_nodes=False`` 只跳过「多行标量 / 多行 flow」那两条 —— 它们防的是
    **区间替换**把节点边界改坏；``delete_path`` 做的是**整行删除**，不依赖节点边界，
    且删除后仍要过回读校验（结构不符不落盘）。多行标量（如长 description）在真实
    profile 里很常见，一律拒绝会让迁移无法完成。
    """
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        if isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)):
            raise EditRefused(
                f"文件含 anchor/alias（第 {token.start_mark.line + 1} 行）⇒ "
                f"区间替换可能改坏共用节点；{_REFUSAL_HINT}"
            )

    documents = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    if len(documents) > 1:
        raise EditRefused(
            f"文件含 {len(documents)} 个 YAML 文档 ⇒ 不知道改哪一篇；{_REFUSAL_HINT}"
        )
    root = documents[0] if documents else None
    if root is None:
        return None
    if strict_nodes:
        _check_nodes(root)
    return root


def _check_nodes(node: yaml.Node) -> None:
    """递归拒绝「边界不可靠」的节点形态 · Reject nodes with unreliable marks."""
    if isinstance(node, yaml.ScalarNode):
        if node.start_mark.line != node.end_mark.line:
            raise EditRefused(
                f"文件含多行标量（第 {node.start_mark.line + 1} 行起）⇒ "
                f"区间边界含换行，替换会破坏结构；{_REFUSAL_HINT}"
            )
        return
    if isinstance(node, yaml.SequenceNode):
        if node.flow_style and node.start_mark.line != node.end_mark.line:
            raise EditRefused(
                f"文件含多行 flow 列表（第 {node.start_mark.line + 1} 行起）⇒ "
                f"缩进推断不可靠；{_REFUSAL_HINT}"
            )
        for item in node.value:
            _check_nodes(item)
        return
    if isinstance(node, yaml.MappingNode):
        if node.flow_style and node.start_mark.line != node.end_mark.line:
            raise EditRefused(
                f"文件含多行 flow 对象（第 {node.start_mark.line + 1} 行起）⇒ "
                f"缩进推断不可靠；{_REFUSAL_HINT}"
            )
        for key_node, value_node in node.value:
            _check_nodes(key_node)
            _check_nodes(value_node)


# ── 值渲染 · Render a single value ──────────────────────────────────────


def render_leaf(value: Any) -> str:
    """把一个叶子值渲染成**单行** YAML · Render one leaf value as one line."""
    if isinstance(value, dict):
        raise EditRefused("不支持写入对象值 ⇒ 请按子键逐个写（例如 runtime.ack.mode=text）")
    dumped = yaml.safe_dump(
        value, default_flow_style=True, allow_unicode=True, sort_keys=False
    )
    dumped = dumped.removesuffix("\n...\n")
    dumped = dumped.rstrip("\n")
    if "\n" in dumped:
        raise EditRefused(
            "值的渲染结果跨行（字符串含换行 / 过长）⇒ 无法做单行区间替换；"
            "请改用单个键或手工编辑 profile.yaml"
        )
    return dumped


# ── 编辑入口 · The editing entry point ──────────────────────────────────


def set_path(text: str, path: Sequence[str], value: Any) -> str:
    """把 ``path`` 设为 ``value``，返回新文本（其余字节逐字不变）。

    三种形态（验收口径）：
      - 键存在 ⇒ 只替换该值节点的区间
      - 父块存在、键不存在 ⇒ 按父块缩进插入一行
      - 父块不存在 ⇒ 文件末尾追加新块（含必要的嵌套层）
    """
    segments = [str(segment).strip() for segment in path]
    if not segments or any(not segment for segment in segments):
        raise EditRefused("键路径为空")
    expected = _expected_after(text, segments, value)

    root = parse_document(text)
    if root is None:
        new_text = _append_block(text, segments, value)
        return _verified(text, new_text, expected)
    if not isinstance(root, yaml.MappingNode):
        raise EditRefused(
            f"顶层不是对象（{_kind(root)}）⇒ 无法按键写入；{_REFUSAL_HINT}"
        )

    node: yaml.Node | None = root
    parent_key_node: yaml.ScalarNode | None = None
    for depth, segment in enumerate(segments):
        if node is None:
            new_text = _append_block(text, segments[depth:], value)
            return _verified(text, new_text, expected)
        if not isinstance(node, yaml.MappingNode):
            raise EditRefused(
                f"「{'.'.join(segments[:depth])}」当前是 {_kind(node)}，不是对象 ⇒ 不能写入子键"
            )
        matches = _children(node, segment)
        if len(matches) > 1:
            raise EditRefused(
                f"「{'.'.join(segments[: depth + 1])}」在同一层出现 {len(matches)} 次 ⇒ "
                f"不知道改哪一个；{_REFUSAL_HINT}"
            )
        if not matches:
            if depth == 0:
                new_text = _append_block(text, segments, value)
            else:
                new_text = _insert_under(
                    text, node, parent_key_node, segments[depth:], value
                )
            return _verified(text, new_text, expected)
        key_node, value_node = matches[0]
        if depth == len(segments) - 1:
            new_text = _replace_leaf(text, value_node, value, ".".join(segments))
            return _verified(text, new_text, expected)
        node, parent_key_node = value_node, key_node

    return text  # pragma: no cover - 循环必然在末段返回


# ── 内部：定位与改写 · Locate + rewrite ─────────────────────────────────


def delete_path(text: str, path: Sequence[str]) -> str:
    """删除 ``path`` 这个叶子键（**整行**删除，其余字节逐字不变）。

    只做能证明安全的事：目标必须是标量/单行列表，且删除后回读结构与
    「旧文档 − 该键」逐值相等，否则拒绝。

    Raises:
        EditRefused: 键不存在 / 目标是对象 / 多行形态 / 回读不符。
    """
    segments = [str(segment).strip() for segment in path]
    if not segments or any(not segment for segment in segments):
        raise EditRefused("键路径为空")

    root = _load_document(text, strict_nodes=False)
    if not isinstance(root, yaml.MappingNode):
        raise EditRefused(f"「{'.'.join(segments)}」不存在 ⇒ 无需删除")

    node: yaml.Node = root
    for depth, segment in enumerate(segments):
        if not isinstance(node, yaml.MappingNode):
            raise EditRefused(f"「{'.'.join(segments[:depth])}」不是对象 ⇒ 键不存在")
        matches = _children(node, segment)
        if len(matches) > 1:
            raise EditRefused(
                f"「{'.'.join(segments[: depth + 1])}」在同一层出现 {len(matches)} 次 ⇒ "
                f"不知道删哪个；{_REFUSAL_HINT}"
            )
        if not matches:
            raise EditRefused(f"「{'.'.join(segments)}」不存在 ⇒ 无需删除")
        key_node, value_node = matches[0]
        if depth == len(segments) - 1:
            return _verified(text, _delete_node_line(text, key_node, value_node), _without(text, segments))
        node = value_node

    raise EditRefused("键路径为空")  # pragma: no cover - 循环必然在末段返回


def _delete_node_line(text: str, key_node: yaml.ScalarNode, value_node: yaml.Node) -> str:
    """删掉「键所在那一行」（键与值必须在同一行，且值不是块级结构）."""
    if isinstance(value_node, yaml.MappingNode):
        raise EditRefused("目标是对象 ⇒ 拒绝整段删除（会删掉一片配置）；请手工编辑")
    if isinstance(value_node, yaml.SequenceNode) and not value_node.flow_style:
        raise EditRefused("目标是多行列表 ⇒ 拒绝整段删除；请手工编辑")
    if key_node.start_mark.line != value_node.end_mark.line:
        raise EditRefused("键与值不在同一行 ⇒ 区间边界不可靠；请手工编辑")
    lines = text.splitlines(keepends=True)
    index = key_node.start_mark.line
    if index >= len(lines):  # pragma: no cover - 标记越界兜底
        raise EditRefused("键的行号越界 ⇒ 拒绝删除")
    rest = "".join(lines[:index] + lines[index + 1 :])
    return rest


def _without(text: str, segments: Sequence[str]) -> dict:
    """「旧文档 − 该键」的预期结构 · Expected document after deleting the key."""
    data = yaml.safe_load(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise EditRefused("profile.yaml 顶层不是对象 ⇒ 拒绝改写")
    node: Any = data
    for segment in segments[:-1]:
        node = node.get(segment) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            raise EditRefused(f"「{segment}」不是对象 ⇒ 键不存在")
    node.pop(segments[-1], None)
    return data


def _children(mapping: yaml.MappingNode, name: str):
    """``mapping`` 里键名等于 ``name`` 的 (key, value) 对（可能多对 ⇒ 调用方判重）."""
    return [
        (key_node, value_node)
        for key_node, value_node in mapping.value
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == name
    ]


def _kind(node: yaml.Node) -> str:
    if isinstance(node, yaml.MappingNode):
        return "对象"
    if isinstance(node, yaml.SequenceNode):
        return "列表"
    return "标量"


def _replace_leaf(text: str, node: yaml.Node, value: Any, dotted: str) -> str:
    """替换一个已存在的叶子值（只动它的 ``start..end`` 区间）."""
    if isinstance(node, yaml.MappingNode):
        raise EditRefused(
            f"「{dotted}」当前是对象 ⇒ 拒绝整体覆盖（会删掉一片配置）；请写子键"
        )
    if isinstance(node, yaml.SequenceNode) and not node.flow_style:
        raise EditRefused(
            f"「{dotted}」当前是多行列表 ⇒ 拒绝整体覆盖；{_REFUSAL_HINT}"
        )
    rendered = render_leaf(value)
    start, end = node.start_mark.index, node.end_mark.index
    if start == end:
        # 空值（`key:` 后面什么都没有）：冒号后插入，必要时补一个空格
        spacer = "" if start == 0 or text[start - 1].isspace() else " "
        return text[:start] + spacer + rendered + text[end:]
    return text[:start] + rendered + text[end:]


def _insert_under(
    text: str,
    mapping: yaml.MappingNode,
    mapping_key_node: yaml.ScalarNode | None,
    tail: Sequence[str],
    value: Any,
) -> str:
    """在父块内部按子键缩进插入（父块存在、键或中间块不存在）."""
    if mapping.flow_style:
        raise EditRefused(
            "父块是 flow 风格（{…}）⇒ 文本级插入不可靠；"
            "请把该块改成块风格或手工编辑 profile.yaml"
        )
    children = list(mapping.value)
    if children:
        indent = children[0][0].start_mark.column
        after_line = max(_last_line(child_value) for _, child_value in children)
    else:  # 空块（理论上块风格不会有子节点，兜底按父键缩进 + 2）
        base_column = mapping_key_node.start_mark.column if mapping_key_node else 0
        indent = base_column + INDENT
        after_line = _last_line(mapping)
    return _insert_lines(text, after_line, _block_lines(tail, value, indent))


def _append_block(text: str, tail: Sequence[str], value: Any) -> str:
    """文件末尾追加新块（父块完全不存在时）."""
    block = "".join(line + "\n" for line in _block_lines(tail, value, 0))
    if not text.strip():
        return block
    prefix = "" if text.endswith("\n") else "\n"
    if not text.endswith("\n\n"):
        prefix += "\n"  # 顶层新块前留一个空行（只增行，不改旧行）
    return text + prefix + block


def _block_lines(tail: Sequence[str], value: Any, indent: int) -> list[str]:
    """把 ``a.b.c=value`` 渲染成带缩进的若干行 · Render a nested block."""
    lines: list[str] = []
    for offset, segment in enumerate(tail[:-1]):
        lines.append(" " * (indent + offset * INDENT) + f"{segment}:")
    lines.append(
        " " * (indent + (len(tail) - 1) * INDENT)
        + f"{tail[-1]}: {render_leaf(value)}"
    )
    return lines


def _last_line(node: yaml.Node) -> int:
    """节点**内容**所在的最后一行（0 基）· Last content line of a node."""
    line = node.end_mark.line
    if node.end_mark.column == 0 and line > node.start_mark.line:
        line -= 1
    return line


def _insert_lines(text: str, after_line: int, new_lines: Sequence[str]) -> str:
    """在第 ``after_line`` 行（0 基）之后插入若干行."""
    lines = text.splitlines(keepends=True)
    if after_line + 1 > len(lines):  # pragma: no cover - 标记越界兜底
        after_line = len(lines) - 1
    if not lines[after_line].endswith("\n"):
        lines[after_line] += "\n"
    replacement = [line + "\n" for line in new_lines]
    return "".join(lines[: after_line + 1] + replacement + lines[after_line + 1 :])


# ── 回读校验 · Read-back verification ───────────────────────────────────


def _expected_after(text: str, segments: Sequence[str], value: Any) -> dict:
    """「旧文档 + 本次改动」应得的结构 · Expected document after the edit."""
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:  # 调用方按「解析失败」处理
        raise EditRefused(f"profile.yaml 解析失败，拒绝改写：{exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise EditRefused("profile.yaml 顶层不是对象 ⇒ 拒绝改写")
    node: dict = data
    for segment in segments[:-1]:
        child = node.get(segment)
        if child is None:
            child = node[segment] = {}
        if not isinstance(child, dict):
            raise EditRefused(
                f"「{segment}」当前是标量/列表 ⇒ 不能写入子键；{_REFUSAL_HINT}"
            )
        node = child
    node[segments[-1]] = value
    return data


def _verified(old_text: str, new_text: str, expected: dict) -> str:
    """回读校验：文本结果必须与预期结构逐值相等，否则拒绝落盘."""
    try:
        actual = yaml.safe_load(new_text) if new_text.strip() else {}
    except yaml.YAMLError as exc:
        raise EditRefused(f"改写后的文本无法解析（内部错误，未落盘）：{exc}") from exc
    if actual != expected:
        raise EditRefused(
            "改写后的文本与预期结构不一致（内部错误，未落盘）—— "
            "拒绝把「看起来像对」的文件写进去"
        )
    return new_text


__all__ = [
    "INDENT",
    "EditRefused",
    "delete_path",
    "parse_document",
    "render_leaf",
    "set_path",
]
