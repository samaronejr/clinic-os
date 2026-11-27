"""Check the test-facing KEK transport graph without importing it."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

_ENTRIES: Final = ("ops.testing.pidfd_command", "ops.testing.kill_domain_client")
_LAUNCHER: Final = "ops.testing.kill_domain_launcher"
_STANDARD: Final = frozenset(
    {
        "__future__",
        "collections",
        "concurrent",
        "contextlib",
        "dataclasses",
        "datetime",
        "errno",
        "fcntl",
        "hashlib",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "secrets",
        "select",
        "shutil",
        "signal",
        "stat",
        "struct",
        "subprocess",
        "sys",
        "threading",
        "time",
        "typing",
    }
)
_DYNAMIC: Final = frozenset(
    {
        "__import__",
        "import_module",
        "exec_module",
        "eval",
        "exec",
        "CDLL",
        "PyDLL",
        "dlopen",
        "dlsym",
    }
)


def _deny(reason: str) -> None:
    raise ValueError(reason)


def _call_shape(n: ast.AST) -> None:
    if isinstance(n, ast.Call) and not isinstance(n.func, (ast.Name, ast.Attribute)):
        _deny("unknown transport call expression")
    if isinstance(n, ast.Attribute) and (
        n.attr.startswith("__") or n.attr == "modules"
    ):
        _deny("unknown reflective transport edge")


def _imports(tree: ast.AST, module: str) -> set[str]:
    result: set[str] = set()
    for n in ast.walk(tree):
        _call_shape(n)
        if isinstance(n, ast.Import):
            result.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            if any(a.name == "*" for a in n.names):
                _deny("unknown wildcard transport edge")
            parent = module.rpartition(".")[0]
            if n.level not in (0, 1):
                _deny("unknown relative transport edge")
            base = (parent + "." if n.level else "") + (n.module or "")
            if base.rstrip(".") == "ops.testing":
                result.update("ops.testing." + a.name for a in n.names)
            else:
                result.add(base)
        elif isinstance(n, (ast.Name, ast.Attribute)):
            token = n.id if isinstance(n, ast.Name) else n.attr
            if token in _DYNAMIC or token in {
                "getattr",
                "setattr",
                "globals",
                "vars",
                "load_module",
                "exec_module",
            }:
                _deny("unknown or dynamic transport operation")
    return result


def verify_graph(
    sources: Mapping[str, str], entries: tuple[str, ...] = _ENTRIES
) -> tuple[str, ...]:
    """Trace every repository edge; accept only the explicit stdlib leaf grammar."""
    active = list(entries)
    seen: set[str] = set()
    while active:
        module = active.pop()
        if module in seen:
            continue
        if module == _LAUNCHER or module not in sources:
            _deny("native or unknown transport edge")
        seen.add(module)
        for edge in _imports(ast.parse(sources[module]), module):
            if edge in sources:
                active.append(edge)
            elif edge.partition(".")[0] not in _STANDARD:
                _deny("unrecognized transport dependency")
    return tuple(sorted(seen))


def checkout(root: Path) -> tuple[str, ...]:
    """Use actual source files for the transport closure, not a module list."""
    folder = root / "ops/testing"
    sources = {
        "ops.testing." + p.stem: p.read_text(encoding="utf-8")
        for p in folder.glob("*.py")
    }
    return verify_graph(sources)
