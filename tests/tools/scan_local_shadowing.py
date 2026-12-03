"""静态扫描：函数内「调用在前、局部赋值在后」的模块级名遮蔽 ⇒ UnboundLocalError 预检。

事故（docs/design/flute-adapter.md · 问题 1）：``core.py`` 的 ``_process_for_profile()`` 里
先调用模块级函数 ``_flute_conv_id(msg, orig)``（第 2096 行），后在同一函数里
写了 ``_flute_conv_id = ...``（第 2115 行）。Python 的作用域规则是**整个函数**
为单位 ⇒ 第 2096 行的名字解析到**局部变量**（尚未赋值）⇒

    UnboundLocalError: cannot access local variable '_flute_conv_id'
                       where it is not associated with a value

本脚本把这类「调用在前、局部赋值在后」的遮蔽静态找出来，进 pytest 断言零命中。

两条判据（**别改回 ``ast.walk(target)`` 收名字**，那是历史上误报的根源）：

1. **绑定**只认**裸 Name 目标** —— ``x = …`` / ``x: T = …`` / ``x += 1`` /
   ``for x in …`` / ``with … as x`` / ``except … as x`` / ``del x`` / ``import x`` /
   ``def x`` / ``(x, y) = …`` 解包。``obj.attr = …`` 与 ``obj[k] = …``、``obj[k] += f()``
   都是**运行时容器写入**，不绑定任何名字（``f`` 只是被读取）。
2. **调用**只在本作用域内比较行号。嵌套 ``def`` / ``lambda`` / ``class`` 自成作用域，
   其函数体行号与外层的绑定行不可比（嵌套体行号往往更小）⇒ 一并比较是第二类误报。
   已知不覆盖：嵌套定义的装饰器/默认值确实在外层求值，但极罕见；本扫描宁可漏报
   也不误报（零命中是 CI 断言，一次误报就会让人把整条防线删掉）。
"""

from __future__ import annotations

import ast
import pathlib
import sys


def target_names(target: ast.AST) -> list[str]:
    """赋值目标里**真正构成局部绑定**的名字 —— 只有裸 ``Name``（含解包）。

    Python 的作用域规则：只有「给一个名字本身赋值」才让它在函数里变成局部名。

    ===============================  ==========
    目标形状                          是否绑定
    ===============================  ==========
    ``x = …`` / ``x: T = …`` / ``x += 1``   是
    ``(x, y) = …`` / ``[x, *rest] = …``     是（解包逐项）
    ``obj.attr = …``                        否（属性写入）
    ``obj[k] = …`` / ``obj[k] += f()``      否（下标写入）
    ===============================  ==========

    最后一行正是历史误报的来源：``obj[k] += f()`` 的 AST 目标是 ``Subscript``，
    ``ast.walk(target)`` 会把**表达式里的** ``f``（只是读取）也当成被绑定的名字。
    """
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in target.elts:
            out += target_names(elt)
        return out
    if isinstance(target, ast.Starred):
        return target_names(target.value)
    return []


def _bindings(node: ast.AST) -> list[str]:
    """一条语句里被**绑定的名字**（赋值/for/with/except/del/walrus/import）。"""
    out: list[str] = []
    if isinstance(node, ast.Assign):
        for target in node.targets:
            out += target_names(target)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor)):
        out += target_names(node.target)
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        out += target_names(node.optional_vars)
    elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
        out.append(node.name)
    elif isinstance(node, ast.Delete):
        # ``del x`` 同样让 x 在函数里成为局部名（未赋值就调用 ⇒ UnboundLocalError）
        for target in node.targets:
            out += target_names(target)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            out.append((alias.asname or alias.name).split(".")[0])
    return out


def module_level_names(tree: ast.Module) -> dict[str, int]:
    """模块顶层作用域里的名字（def / import / 赋值）→ 行号。"""
    names: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names[node.name] = node.lineno
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names[(alias.asname or alias.name).split(".")[0]] = node.lineno
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = getattr(node, "targets", None) or [getattr(node, "target", None)]
            for target in targets:
                if target is None:
                    continue
                for name in target_names(target):
                    names[name] = node.lineno
    return names


def _iter_own_scope(nodes: list[ast.AST]):
    """只遍历**本作用域**的节点：遇到嵌套 def / lambda / class 就停下（它们自成作用域）。

    注意：嵌套定义的装饰器/默认值其实在外层求值，本函数一并跳过（见模块 docstring
    的「已知不覆盖」）。
    """
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield node
        yield from _iter_own_scope(list(ast.iter_child_nodes(node)))


def collect_scopes(
    tree: ast.Module,
) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, dict[str, int], set[str], str]]:
    """收集每个函数**顶层作用域**（不下钻嵌套 def / lambda / class）。

    Returns: ``[(fn_node, {被绑定名: 首次绑定行}, {global 声明名}, 函数名)]``
    """
    scopes = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        assigned: dict[str, int] = {}
        declared_global: set[str] = set()

        def bind(name: str, lineno: int) -> None:
            if name not in assigned:
                assigned[name] = lineno

        def visit(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                return  # 新作用域：它的绑定与本函数无关
            if isinstance(node, ast.Global):
                declared_global.update(node.names)
                return
            if isinstance(node, ast.NamedExpr):
                for n in ast.walk(node.target):
                    if isinstance(n, ast.Name):
                        bind(n.id, node.lineno)
            for name in _bindings(node):
                bind(name, getattr(node, "lineno", 0))
            for child in ast.iter_child_nodes(node):
                visit(child)

        for stmt in fn.body:
            visit(stmt)
        scopes.append((fn, assigned, declared_global, fn.name))
    return scopes


def find_shadowing_violations(source: str, filename: str = "<src>") -> list[str]:
    """返回「调用在前、局部赋值在后」的遮蔽违规描述列表。"""
    tree = ast.parse(source, filename=filename)
    module_names = module_level_names(tree)
    violations: list[str] = []
    for fn, assigned, declared_global, fn_name in collect_scopes(tree):
        # 只看**本作用域**的调用：嵌套 def / lambda 里的调用用的是另一套作用域，
        # 行号与前者的绑定行不可比（嵌套函数的行号可能更小），拿它判遮蔽是误报。
        for call in [n for n in _iter_own_scope(list(fn.body)) if isinstance(n, ast.Call)]:
            func = call.func
            if not isinstance(func, ast.Name):
                continue
            name = func.id
            if name not in module_names or name in declared_global:
                continue
            first_bind = assigned.get(name)
            if first_bind is not None and first_bind > call.lineno:
                violations.append(
                    f"{filename}:{call.lineno} in {fn_name}() — 调用 {name}() 在前，"
                    f"同函数内第 {first_bind} 行才局部赋值 ⇒ UnboundLocalError"
                )
    return violations


def main(roots: list[str]) -> int:
    files = sorted(p for root in roots for p in pathlib.Path(root).rglob("*.py"))
    all_violations: list[str] = []
    for path in files:
        all_violations += find_shadowing_violations(
            path.read_text(encoding="utf-8"), str(path)
        )
    print(f"扫描文件数: {len(files)}")
    if all_violations:
        print(f"❌ 命中 {len(all_violations)} 处遮蔽风险：")
        for v in all_violations:
            print(f"  {v}")
        return 1
    print("✅ 未发现「调用在前、局部赋值在后」的模块级名遮蔽")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["src"]))
