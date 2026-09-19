"""重启通知标题的图标形态 · scripts/startup_notify.py

脚本体是「顶层即刻执行 + 真网络调用」的运维脚本（import 即发飞书）⇒ 不能 import 进来测。
做法：从**随仓库发布的真源码**里用 AST 取出构造 `head` 的那段模块级 if/else，在隔离命名空间
里执行 —— 测的是真源码，不是复制品，也不需要桩网络。

规则（用户裁定）：
  ① profile.yaml 配了 icon ⇒ 只用它自己的图标（不再叠加固定图标）
  ② 未配 icon            ⇒ 回落默认羊图标
"""
import ast
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "startup_notify.py"

GATEWAY_ICON = "\U0001F4E1"   # 固定网关图标（本卡要移除的前缀）
SHEEP_ICON = "\U0001F411"     # 默认羊图标


def _head_block() -> ast.If:
    """源码现场解析：定位构造 head 的模块级 `if profile_icon:` 块（不硬编码行号）。"""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "profile_icon":
            return node
    raise AssertionError("scripts/startup_notify.py 里找不到构造 head 的模块级 if profile_icon 块")


def _render_head(icon: str, name: str = "\u793a\u4f8b\u7f8a") -> str:
    ns = {"profile_icon": icon, "profile_name": name}
    block = ast.Module(body=[_head_block()], type_ignores=[])
    exec(compile(block, "<startup_notify:head>", "exec"), ns)
    return ns["head"]


def test_icon_set_uses_agent_icon_only():
    """配了 icon ⇒ 只显示它自己的图标，不再附加固定网关图标。"""
    out = _render_head("\U0001F98A")
    assert out == "\U0001F98A \u793a\u4f8b\u7f8a\u7f51\u5173\u5df2\u91cd\u542f\u5b8c\u6210"
    assert GATEWAY_ICON not in out
    assert out.count("\U0001F98A") == 1


def test_no_icon_falls_back_to_sheep():
    """未配 icon ⇒ 默认羊图标。"""
    assert _render_head("") == SHEEP_ICON + " \u793a\u4f8b\u7f8a\u7f51\u5173\u5df2\u91cd\u542f\u5b8c\u6210"
