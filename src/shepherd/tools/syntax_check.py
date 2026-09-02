"""Syntax checker — called by write_file to detect new errors after write.

Records pre-existing errors before write, checks again after write,
and surfaces only newly-introduced syntax issues.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from typing import Any

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    import tomllib
    HAS_TOML = True
except ImportError:
    try:
        import tomli as tomllib
        HAS_TOML = True
    except ImportError:
        HAS_TOML = False


def check_syntax(path: str | Path) -> dict[str, Any]:
    """Check file syntax and return a list of errors.

    Returns:
        {"passed": bool, "errors": [{"line": int, "error": str}, ...]}
    """
    path = Path(path)
    errors: list[dict[str, Any]] = []

    if not path.exists():
        return {"passed": True, "errors": []}

    try:
        content = path.read_text(encoding="utf-8")
    except Exception as exc:
        return {"passed": False, "errors": [{"line": 0, "error": f"ReadError: {exc}"}]}

    suffix = path.suffix.lower()

    if suffix == ".py":
        errors = _check_python(content)
    elif suffix == ".json":
        errors = _check_json(content)
    elif suffix in (".yaml", ".yml"):
        errors = _check_yaml(content)
    elif suffix == ".toml":
        errors = _check_toml(content)

    return {"passed": len(errors) == 0, "errors": errors}


def _check_python(content: str) -> list[dict[str, Any]]:
    """Check Python syntax with ast.parse()."""
    try:
        ast.parse(content)
        return []
    except SyntaxError as exc:
        return [{"line": exc.lineno or 0, "error": f"SyntaxError: {exc.msg}"}]


def _check_json(content: str) -> list[dict[str, Any]]:
    """Check JSON syntax with json.loads()."""
    try:
        json.loads(content)
        return []
    except json.JSONDecodeError as exc:
        return [{"line": exc.lineno, "error": f"JSONDecodeError: {exc.msg}"}]


def _check_yaml(content: str) -> list[dict[str, Any]]:
    """Check YAML syntax with yaml.safe_load()."""
    if not HAS_YAML:
        return []  # yaml not installed — skip check silently
    try:
        yaml.safe_load(content)
        return []
    except yaml.YAMLError as exc:
        if hasattr(exc, "problem_mark") and exc.problem_mark:
            return [{"line": exc.problem_mark.line + 1, "error": f"YAMLError: {exc.problem}"}]
        return [{"line": 0, "error": f"YAMLError: {exc}"}]


def _check_toml(content: str) -> list[dict[str, Any]]:
    """Check TOML syntax with tomllib.loads()."""
    if not HAS_TOML:
        return []  # toml not installed — skip check silently
    try:
        tomllib.loads(content)
        return []
    except Exception as exc:
        return [{"line": 0, "error": f"TOMLParsingError: {exc}"}]


def error_fingerprints(errors: list[dict[str, Any]]) -> set[str]:
    """Generate stable fingerprints for error comparison (line-number-agnostic).

    Two errors are the same if their error messages match — line numbers
    may shift after an edit, but the error type + message is stable.
    """
    return {e.get("error", "") for e in errors}
