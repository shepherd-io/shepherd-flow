"""防回归守卫 · 模块级 ``pytest.skip(`` 必须带 ``allow_module_level=True``。

为什么存在 · Why this test exists
---------------------------------
pytest 在**收集期**导入每一个测试模块。在导入期（模块级）调用 ``pytest.skip()``
而**不带** ``allow_module_level=True``，pytest 并不「跳过这个文件」——它抛
``CollectError``，于是**整个 session 在收集阶段判死**：一条用例都不跑，读数变成
``collected ... / 1 error``，整套测试对 CI 的绿灯贡献**归零**。

这正是 shepherd-flow 在 ``e251e11`` 之后的形态：CI ``Tests - main`` 每次推 main
全红，挂点在**收集期**、且与 Python 版本无关（3.11 / 3.12 同样死）。成因是
``tests/test_delivery_ownership_vectors.py`` 在**模块级**取跨仓向量清单，CI 上没有
并列的牧笛仓库 ⇒ 直接 ``pytest.skip(...)``（缺 ``allow_module_level``）。

「静默跳过」的伪装性在于：它看起来像通过。本守卫把这条写法钉在收集期之前 ——
一旦有人再写一遍，本用例**直接变红并指出文件与行号**。

判据 · What fails
-----------------
``tests/`` 下任何 ``.py``，在**导入期会执行**的位置（模块体，以及模块级
``if`` / ``try`` / ``with`` / ``for`` 的体）调用 ``pytest.skip(...)`` 或裸
``skip(...)``（``from pytest import skip``）时，**必须**带 ``allow_module_level``
关键字。函数/类（含 ``lambda``）体内不受此限 —— 那里是**用例/夹具执行期**，
``pytest.skip()`` 本来就是正确用法。

为什么静态扫描而不是「跑一遍看有没有 error」· Why static, not a trial run
-----------------------------------------------------------------------
收集期的 ``CollectError`` 会让**本次 pytest 进程本身**以非零码终止。想「跑一遍
来检测」就必须有一个不会死的进程 —— 而它已经死了。所以判据只能落在**导入之前**：
用 ``ast`` 扫源码。扫描器自带正反对照用例（``test_scanner_detects_a_planted_violation``），
防止守卫本身空转腐烂。

跑法 · How to run
-----------------
``pytest tests/test_module_level_skip_guard.py -q``
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

#: 被守卫的根 —— 本文件所在目录（``tests/``）
TESTS_DIR = Path(__file__).resolve().parent

#: 进入这些节点即「已不在导入期」：其内部是**调用期**代码，不属模块级
_NON_IMPORT_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

#: 认定写法的关键字 —— 缺它 = 收集期判死
_REQUIRED_KEYWORD = "allow_module_level"


@dataclass(frozen=True)
class Violation:
    """一条违规写法：文件 + 行号 + 原文，便于直接定位。"""

    path: Path
    lineno: int
    source: str

    def __str__(self) -> str:
        return f"{self.path}:{self.lineno}: {self.source}"


def _is_module_level_skip(node: ast.AST) -> TypeGuard[ast.Call]:
    """``pytest.skip(...)`` 或裸 ``skip(...)``（``from pytest import skip``）。"""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr == "skip"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pytest"
        )
    return isinstance(func, ast.Name) and func.id == "skip"


def _has_allow_module_level(node: ast.Call) -> bool:
    return any(keyword.arg == _REQUIRED_KEYWORD for keyword in node.keywords)


def scan_module_level_skips(path: Path) -> list[Violation]:
    """产出 ``path`` 里「导入期执行、且未带 allow_module_level」的 skip 调用。

    只走**模块级**语句：模块体，以及 ``if`` / ``try`` / ``with`` / ``for`` /
    ``while`` 的体（用 ``body`` / ``orelse`` / ``finalbody`` / ``handlers`` 递归）。
    不进入函数与类 —— 那里是调用期。
    """
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    violations: list[Violation] = []

    def walk(statements: list[ast.stmt]) -> None:
        for statement in statements:
            if isinstance(statement, _NON_IMPORT_SCOPES):
                continue  # 函数/类体内 = 调用期，不受本守卫约束
            # 模块级的裸调用在 AST 里是 `Expr(value=Call)` —— 必须**解一层**，
            # 否则 `pytest.skip(...)` 永远匹配不到（守卫会静默空转）。
            node = statement.value if isinstance(statement, ast.Expr) else statement
            if _is_module_level_skip(node) and not _has_allow_module_level(node):
                text = (
                    lines[statement.lineno - 1].strip()
                    if 1 <= statement.lineno <= len(lines)
                    else ""
                )
                violations.append(Violation(path, statement.lineno, text))
            for field in ("body", "orelse", "finalbody"):
                inner = getattr(statement, field, None)
                if isinstance(inner, list):
                    walk(inner)
            for handler in getattr(statement, "handlers", []):
                walk(handler.body)

    walk(tree.body)
    return violations


def _all_test_sources() -> list[Path]:
    return sorted(p for p in TESTS_DIR.rglob("*.py") if "__pycache__" not in p.parts)


def test_no_module_level_pytest_skip_without_allow_module_level():
    violations = [v for path in _all_test_sources() for v in scan_module_level_skips(path)]
    assert not violations, (
        "模块级 pytest.skip() 未带 allow_module_level=True —— 这会让**整套测试**在"
        "收集期判死（读数变成 collected ... / 1 error，全仓零覆盖），而不是只跳过这一个文件：\n"
        + "\n".join(f"  {v}" for v in violations)
        + "\n修法：模块级 skip ⇒ pytest.skip(..., allow_module_level=True)；"
        "若只是个别用例/夹具需要跳过，把它挪进用例或夹具体内。"
    )


def test_scanner_detects_a_planted_violation(tmp_path: Path):
    """自证有效：扫描器必须抓到一条**真实**违规写法，否则守卫本身是空转的。"""
    planted = tmp_path / "test_planted.py"
    planted.write_text("import pytest\n\n\npytest.skip('planted')\n", encoding="utf-8")
    hits = scan_module_level_skips(planted)
    assert len(hits) == 1, f"应恰好命中 1 条，实得 {hits}"
    assert hits[0].lineno == 4

    compliant_module_level = tmp_path / "test_compliant_module_level.py"
    compliant_module_level.write_text(
        "import pytest\n\n\npytest.skip('ok', allow_module_level=True)\n",
        encoding="utf-8",
    )
    assert scan_module_level_skips(compliant_module_level) == []

    fixture_level = tmp_path / "test_fixture_level.py"
    fixture_level.write_text(
        "import pytest\n\n\ndef test_x():\n    pytest.skip('use-case level')\n",
        encoding="utf-8",
    )
    assert scan_module_level_skips(fixture_level) == []
