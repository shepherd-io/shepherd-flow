"""配置消费者扫描器 · Config consumer scanner.

消费者（谁在代码里读这个键）**从代码扫描得出**，不人工登记 —— 人工登记的行号
必然漂移，而漂移的事实表比没有更危险（``docs/design/configuration.md`` §2.1）。

本模块是**唯一实现**：``scripts/gen-config-table.py``（生成
``docs/design/configuration-facts.md``）与 ``shepherd profile get``（``refs`` /
``dead`` 字段）共用同一份扫描结果。

「这个键到底有没有消费者」的**判据**也只有一处：:func:`is_dead` ——
``profile get`` 的 ``dead`` 字段、``validate`` 的 ``DEAD_CONFIG`` 档都调它。

三种读取形态（三个读入口）::

    ① load_config_value("model.context_length")       单值入口
    ② load_feature_flag("gateway.storm_fuse.enabled")  布尔入口
    ③ cfg.get("model", {}).get("context_length")       合并配置链式访问
       cfg["model"]["context_length"]                  （启动期读进变量的老形态）

为了不把「真读过」误判成死键，扫描器还认得四种**间接形态**：

- 模块常量 / f-string 常量（``FLAG = "a.b.enabled"`` → ``load_feature_flag(FLAG)``）
- 读入口包装函数（``_load_flag(path)`` 内部的变量，靠**调用点**的常量回填）
- 「子树选择器」函数（``_model_block(cfg) -> cfg.get("model")``）⇒ 返回值继续可解析
- 配置加载函数的返回值（``_read_profile_config(id).get("developer_mode")``）

已知局限（写下来比藏着好）：

- **变量键**（``block.get(key)``）无法静态解析 ⇒ 记进 ``dynamic_blocks``：
  该块被**整体**读取，块下的键**不能**判死（``dead=False``），但没有精确行号。
- **跨模块常量**不做导入解析；本仓现行形态都用本模块内的字符串常量或字面量。
- 名字启发式：``config`` / ``cfg`` / ``_profile_config`` 等参数名视为配置树根
  （见 :data:`CONFIG_ROOT_NAMES`）。它们本来就从合并配置传进来。
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from .config_schema import is_exempt

#: 单值 / 布尔读入口 · The two key-entry functions (§2.1).
KEY_ENTRY_FUNCS: frozenset[str] = frozenset(
    {"load_config_value", "load_feature_flag"}
)

#: 返回「合并后整份配置」的加载函数 —— 由它们的返回值派生的变量视为配置树根。
CONFIG_LOADERS: frozenset[str] = frozenset(
    {
        "load_profile_config",
        "load_instance_config",
        "_read_config",
        "_read_profile_config",
    }
)

#: 合并配置参数的惯用名（启发式，见模块头「已知局限」）。
CONFIG_ROOT_NAMES: frozenset[str] = frozenset(
    {
        "config",
        "cfg",
        "_config",
        "profile_config",
        "_profile_config",
        "merged",
        "merged_config",
        "instance_config",
        "agent_config",
        "instance_cfg",
    }
)

#: 扫描时跳过的目录名 · Directories skipped by the scanner.
SKIP_DIRS: frozenset[str] = frozenset({"__pycache__", ".git", "node_modules"})

#: **事实层自身不是消费者**：``profile_cli/`` 读键是为了**展示**它
#: （``profile show`` / ``profile get``），不是消费它的语义 —— 若把展示算作消费，
#: 每个键都会被自己判活，「死键」这一列就恒为 false（正是要避免的那种谎）。
REF_EXCLUDED_DIRS: frozenset[str] = frozenset({"profile_cli"})

#: 赋值可能藏在复合语句里（``try: ack_cfg = ...``）—— 作用域收集要钻进去
#: （但不进嵌套函数 / 类：那是另一个作用域）。
_COMPOUND_BODIES: tuple[str, ...] = ("body", "orelse", "finalbody")

#: 解析不动点的轮数上限（赋值链再长也够用）· Fixpoint rounds.
_FIXPOINT_ROUNDS = 4


# ── 扫描结果 · Scan result ─────────────────────────────────────


@dataclass(frozen=True)
class ConsumerScan:
    """一次扫描的全部事实 · Everything one scan learned.

    - ``refs[dotted]`` —— 精确读取点（``文件:行``，文件相对仓库根）
    - ``dynamic_blocks`` —— 被「变量键」整体读取的配置块（这些块下的键不判死）
    - ``files_scanned`` —— 扫过的文件数（供生成物写摘要；0 说明扫错了目录）
    """

    refs: Mapping[str, tuple[str, ...]]
    dynamic_blocks: frozenset[str]
    files_scanned: int

    def refs_for(self, path: str) -> list[str]:
        """某个键的读取点（已排序，可直接上屏）· Sorted refs for one key."""
        return list(self.refs.get(path, ()))

    def is_dynamic(self, path: str) -> bool:
        """``path`` 或它的任一祖先块是否被变量键整体读取 · Dynamic block ancestor?"""
        parts = [seg for seg in str(path or "").split(".") if seg]
        for index in range(1, len(parts) + 1):
            if ".".join(parts[:index]) in self.dynamic_blocks:
                return True
        return False


def is_dead(path: str, scan: ConsumerScan) -> bool:
    """schema 认这个键、代码里却没人读 ⇒ 死键 · Registered but unread.

    **判据只有一处实现**：``validate`` 的 ``DEAD_CONFIG`` 档、``profile get`` 的
    ``dead`` 字段、``profile get --all`` 的「死键」段都调本函数 —— 一处判据、多处上屏，
    结论不可能互相打脸（两个屏幕各说一个结论比没有结论更坏）。

    三条**不判死**的例外（宁可漏，不可谎）：

    - 有精确读取点 ⇒ 活着。哪怕 schema 声明 ``reload="never"`` 也不判死：声明是
      **意图**、读取点是**事实**，两者打架时按事实报 —— 死键判据不替作者改声明。
    - 块被变量键整体读取（``tools.file_read`` 这类）⇒ 静态扫描无法证明没人读。
    - 豁免命名空间（``profile.*`` / ``providers.*`` / ``deployment.<platform>.*`` …）
      按动态键查找，扫描**看不见**消费者 ⇒ 判死就是错告。
    """
    if scan.refs_for(path):
        return False
    if scan.is_dynamic(path):
        return False
    return not is_exempt(path)


# ── 表达式解析小工具 · Small expression resolvers ─────────────


def _join(base: str, key: str) -> str:
    return f"{base}.{key}" if base else key


def _literal(node: ast.AST, consts: Mapping[str, str]) -> str | None:
    """把表达式解析成**字符串字面量**（含本模块常量与 f-string 拼接）."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            piece = _literal(value, consts)
            if piece is None:
                return None
            parts.append(piece)
        return "".join(parts)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            piece = _literal(value, consts)
            if piece is not None:
                return piece
        return None
    if isinstance(node, ast.IfExp):
        return _literal(node.body, consts) or _literal(node.orelse, consts)
    return None


def _callable_name(node: ast.AST) -> str:
    """调用的名字（``f(...)`` / ``mod.f(...)`` 都取末段）· Callee name."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _chain_path(
    node: ast.AST,
    paths: Mapping[str, str],
    consts: Mapping[str, str],
    selectors: Mapping[str, str] | None = None,
) -> str | None:
    """把 ``cfg.get("a", {}).get("b")`` / ``cfg["a"]["b"]`` 解析成点分路径.

    返回 ``""`` = 配置树根；``None`` = 解析不出（不是配置读取）。
    ``selectors``：本文件内的「子树选择器」函数 → 它返回的子树路径后缀。
    """
    if isinstance(node, ast.Name):
        if node.id in paths:
            return paths[node.id]
        if node.id in CONFIG_ROOT_NAMES:
            return ""
        return None
    if isinstance(node, ast.Attribute):
        # ``env.config`` 这类「持有点是配置树」的形态
        if node.attr == "config":
            return ""
        return None
    if isinstance(node, ast.Call):
        name = _callable_name(node.func)
        if name in CONFIG_LOADERS:
            return ""
        suffix = (selectors or {}).get(name)
        if suffix is not None:
            if not node.args:
                return suffix
            base = _chain_path(node.args[0], paths, consts, selectors)
            if base is None:
                return None
            return _join(base, suffix)
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and node.args:
            base = _chain_path(func.value, paths, consts, selectors)
            if base is None:
                return None
            key = _literal(node.args[0], consts)
            return None if key is None else _join(base, key)
        return None
    if isinstance(node, ast.Subscript):
        base = _chain_path(node.value, paths, consts, selectors)
        if base is None:
            return None
        key = _literal(node.slice, consts)
        return None if key is None else _join(base, key)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            resolved = _chain_path(value, paths, consts, selectors)
            if resolved is not None:
                return resolved
        return None
    if isinstance(node, ast.IfExp):
        resolved = _chain_path(node.body, paths, consts, selectors)
        return (
            resolved
            if resolved is not None
            else _chain_path(node.orelse, paths, consts, selectors)
        )
    return None


def _collect_target(
    target: ast.AST,
    value: ast.expr,
    out: dict[str, list[ast.expr]],
) -> None:
    if isinstance(target, ast.Name):
        out.setdefault(target.id, []).append(value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        # 元组解包：a, b = load_xxx() —— 不猜每个位置绑的是什么（宁可漏，不可错）
        pass


def _scope_statements(body: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """作用域内的语句**含复合语句块**（try / if / for / with），不含嵌套函数类."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Try):
            for handler in stmt.handlers:
                yield from _scope_statements(handler.body)
        for attribute in _COMPOUND_BODIES:
            nested = getattr(stmt, attribute, None)
            if isinstance(nested, list):
                yield from _scope_statements(nested)


def _first_return(body: Iterable[ast.stmt]) -> ast.Return | None:
    """作用域内第一个 ``return``（不进嵌套函数）· First return in this scope."""
    for stmt in _scope_statements(body):
        if isinstance(stmt, ast.Return):
            return stmt
    return None


# ── 单文件扫描 · Per-file scan ────────────────────────────────


class _FileScanner:
    """扫描一个文件：模块常量 + 每个作用域的赋值（不动点）+ 读取点."""

    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.refs: dict[str, set[str]] = {}
        self.dynamic: set[str] = set()
        #: 本文件里的「读入口包装函数」：函数名 → 第几个位置参数被传给读入口。
        #: 存在理由：``_load_flag(path)`` 里 ``path`` 是变量，但**调用点**传的是
        #: 模块常量（``_load_flag(IMPRINT_ASYNC_FLAG)``）—— 一次跳转就能解析出真键名。
        self.wrappers: dict[str, tuple[int, ...]] = {}
        #: 本文件里的「子树选择器」函数：函数名 → 它返回的子树路径后缀。
        #: 例：``def _model_block(cfg): return cfg.get("model")`` ⇒ ``"model"``。
        self.selectors: dict[str, str] = {}

    # ── 记录 ──
    def _record(self, path: str | None, lineno: int) -> None:
        if not path:
            return
        self.refs.setdefault(path, set()).add(f"{self.relative}:{lineno}")

    # ── 作用域 ──
    def scan_module(self, tree: ast.Module) -> None:
        self.wrappers = _entry_wrappers(tree)
        self.selectors = self._find_selectors(tree)
        self._scan_scope(tree.body, {})

    def _find_selectors(self, tree: ast.Module) -> dict[str, str]:
        """先找出「单参数 ⇒ 返回某配置子树」的小函数 · Selector functions."""
        selectors: dict[str, str] = {}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            params = [arg.arg for arg in node.args.posonlyargs + node.args.args]
            if len(params) != 1:
                continue
            consts, paths = self._resolve_assignments(node.body, {}, {params[0]: ""})
            returned = _first_return(node.body)
            if returned is None or returned.value is None:
                continue
            suffix = _chain_path(returned.value, paths, consts, selectors)
            if suffix:
                selectors[node.name] = suffix
        return selectors

    def _resolve_assignments(
        self,
        body: Iterable[ast.stmt],
        base_consts: Mapping[str, str],
        base_paths: Mapping[str, str],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """按赋值序列解出「名字 → 字符串常量」与「名字 → 配置子树」."""
        consts = dict(base_consts)
        paths = dict(base_paths)
        assignments: dict[str, list[ast.expr]] = {}
        for stmt in _scope_statements(body):
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    _collect_target(target, stmt.value, assignments)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                _collect_target(stmt.target, stmt.value, assignments)

        # 不动点：变量可以链式赋值（a = cfg.get("x"); b = a.get("y")），
        # 也可能被多次重绑（block = cfg.get("memory") → block = block.get("imprint")）
        # ⇒ 每个名字保留**赋值序列**，每轮取「最后一个能解析的」。
        for _ in range(_FIXPOINT_ROUNDS):
            changed = False
            for name, values in assignments.items():
                for value in values:
                    literal_value = _literal(value, consts)
                    if literal_value is not None and consts.get(name) != literal_value:
                        consts[name] = literal_value
                        changed = True
                    resolved = _chain_path(value, paths, consts, self.selectors)
                    if resolved is not None and paths.get(name) != resolved:
                        paths[name] = resolved
                        changed = True
            if not changed:
                break
        return consts, paths

    def _scan_scope(
        self,
        body: Iterable[ast.stmt],
        base_consts: Mapping[str, str],
        base_paths: Mapping[str, str] | None = None,
    ) -> None:
        consts, paths = self._resolve_assignments(body, base_consts, base_paths or {})
        for stmt in body:
            self._walk(stmt, consts, paths)

    # ── 表达式遍历 ──
    def _walk(
        self,
        node: ast.AST,
        consts: Mapping[str, str],
        paths: Mapping[str, str],
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                self._walk(decorator, consts, paths)
            for default in list(node.args.defaults) + [
                d for d in node.args.kw_defaults if d is not None
            ]:
                self._walk(default, consts, paths)
            # 闭包：内层函数继承外层的常量与「变量 → 配置子树」绑定
            # （``imprint_config`` 里的 ``block`` 就是外层变量，``pick()`` 里读它）
            self._scan_scope(node.body, consts, paths)
            return
        if isinstance(node, ast.Lambda):
            self._scan_scope([ast.Expr(value=node.body)], consts, paths)
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._walk(decorator, consts, paths)
            self._scan_scope(node.body, consts, paths)
            return

        if isinstance(node, ast.Call):
            self._inspect_call(node, consts, paths)
        elif isinstance(node, ast.Subscript):
            self._record(_chain_path(node, paths, consts, self.selectors), node.lineno)

        for child in ast.iter_child_nodes(node):
            self._walk(child, consts, paths)

    def _inspect_call(
        self,
        node: ast.Call,
        consts: Mapping[str, str],
        paths: Mapping[str, str],
    ) -> None:
        name = _callable_name(node.func)
        if name in KEY_ENTRY_FUNCS and node.args:
            self._record(_literal(node.args[0], consts), node.lineno)
            return
        positions = self.wrappers.get(name)
        if positions:
            for index in positions:
                if index < len(node.args):
                    self._record(_literal(node.args[index], consts), node.lineno)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
            resolved = _chain_path(node, paths, consts, self.selectors)
            self._record(resolved, node.lineno)
            # 变量键 ⇒ 这个块被整体读取，块下的键不能判死
            if resolved is None or _literal(node.args[0], consts) is None:
                base = _chain_path(node.func.value, paths, consts, self.selectors)
                if base:
                    self.dynamic.add(base)
        else:
            self._record(_chain_path(node, paths, consts, self.selectors), node.lineno)


def _entry_wrappers(tree: ast.Module) -> dict[str, tuple[int, ...]]:
    """读入口的包装函数 · Local helpers that forward a parameter to an entry func.

    ``def _load_flag(path): return load_feature_flag(path, ...)`` ⇒
    ``{"_load_flag": (0,)}``。调用点上 ``_load_flag(IMPRINT_ASYNC_FLAG)`` 的常量
    因此能被解析成真键名（否则这类读取会被误判成死键）。
    """
    wrappers: dict[str, set[int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [arg.arg for arg in node.args.posonlyargs + node.args.args]
        if not params:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call) or not child.args:
                continue
            if _callable_name(child.func) not in KEY_ENTRY_FUNCS:
                continue
            first = child.args[0]
            if isinstance(first, ast.Name) and first.id in params:
                wrappers.setdefault(node.name, set()).add(params.index(first.id))
    return {name: tuple(sorted(indexes)) for name, indexes in wrappers.items()}


# ── 对外入口 · Public API ────────────────────────────────────


def package_root() -> Path:
    """框架自身的包目录（扫描默认根）· The package directory (default scan root)."""
    return Path(__file__).resolve().parent


def _display_base(base: Path) -> Path:
    """行号里的文件路径相对哪个根（仓库根优先）· Root used for display paths."""
    if base.name == "shepherd" and len(base.parents) >= 2:
        return base.parents[1]
    return base.parent


def _iter_python_files(base: Path) -> Iterator[Path]:
    for path in sorted(base.rglob("*.py")):
        relative = path.relative_to(base)
        parts = set(relative.parts[:-1])
        if parts & SKIP_DIRS or parts & REF_EXCLUDED_DIRS:
            continue
        yield path


def _scan(base: Path) -> ConsumerScan:
    display_base = _display_base(base)
    refs: dict[str, set[str]] = {}
    dynamic: set[str] = set()
    count = 0
    for path in _iter_python_files(base):
        if path.name == "config_consumers.py":
            # 扫描器自己的字符串常量不是消费者（否则 schema 的名字会被判活）
            continue
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        count += 1
        try:
            relative = str(path.relative_to(display_base))
        except ValueError:
            relative = str(path)
        scanner = _FileScanner(relative)
        scanner.scan_module(tree)
        for dotted, hits in scanner.refs.items():
            refs.setdefault(dotted, set()).update(hits)
        dynamic.update(scanner.dynamic)
    return ConsumerScan(
        refs={dotted: tuple(sorted(hits)) for dotted, hits in sorted(refs.items())},
        dynamic_blocks=frozenset(sorted(dynamic)),
        files_scanned=count,
    )


_CACHE: dict[str, ConsumerScan] = {}


def scan_consumers(root: str | Path | None = None) -> ConsumerScan:
    """扫描配置消费者（结果按根目录缓存一次）· Scan consumers, cached per root."""
    base = Path(root) if root is not None else package_root()
    key = str(base.resolve())
    cached = _CACHE.get(key)
    if cached is None:
        cached = _scan(base)
        _CACHE[key] = cached
    return cached


def clear_cache() -> None:
    """丢弃扫描缓存（测试与生成器重跑用）· Drop the scan cache."""
    _CACHE.clear()
