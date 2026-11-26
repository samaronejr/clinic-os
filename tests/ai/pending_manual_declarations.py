"""Source-only counterpart to URL inspection for explicitly constructed serializers."""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

from ai.pending_serializer_flow import (
    Function,
    alternatives,
    argument,
    definitions,
    literal_data,
    simple_projection,
)

if TYPE_CHECKING:
    from collections.abc import Iterable


def _leaf(n: ast.AST) -> str:
    if isinstance(n, ast.Name):
        return n.id
    if isinstance(n, ast.Attribute):
        return n.attr
    return _leaf(n.value) if isinstance(n, ast.Subscript) else ""


def _aliases(tree: ast.Module) -> dict[str, str]:
    aliases = {
        a.asname or a.name: a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
        for a in n.names
    }
    # Module bindings only; a name shadowed in a handler is resolved with
    # that handler's possible local assignments below.
    for n in tree.body:
        if isinstance(n, ast.Assign) and isinstance(n.value, (ast.Name, ast.Attribute)):
            aliases.update(
                {
                    t.id: aliases.get(_leaf(n.value), _leaf(n.value))
                    for t in n.targets
                    if isinstance(t, ast.Name)
                }
            )
    return aliases


def _shape(cls: ast.ClassDef, aliases: dict[str, str]) -> tuple[bool, bool, set[str]]:
    hooks = {
        n.name: n
        for n in cls.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    consumed: list[Function | None] = []
    if "to_representation" in hooks:
        consumed.append(hooks["to_representation"])
    children = {aliases.get(_leaf(b), _leaf(b)) for b in cls.bases}
    for n in cls.body:
        if not isinstance(n, (ast.Assign, ast.AnnAssign)):
            continue
        value = n.value
        if value is None:
            continue
        for call in ast.walk(value):
            if not isinstance(call, ast.Call):
                continue
            name = aliases.get(_leaf(call.func), _leaf(call.func))
            children.add(name)
            if name == "SerializerMethodField":
                target = n.targets[0] if isinstance(n, ast.Assign) else n.target
                method = next(
                    (kw.value for kw in call.keywords if kw.arg == "method_name"), None
                )
                consumed.append(
                    hooks.get("get_" + _leaf(target))
                    if method is None
                    else hooks.get(method.value)
                    if isinstance(method, ast.Constant)
                    and isinstance(method.value, str)
                    else None
                )
    return (
        bool(consumed),
        any(fn is None or not simple_projection(fn) for fn in consumed),
        children,
    )


def opaque_shapes(trees: Iterable[ast.Module]) -> tuple[frozenset[str], frozenset[str]]:
    """Close inherited and nested opaque hooks across files without importing them."""
    opaque: set[str] = set()
    impure: set[str] = set()
    deps: dict[str, set[str]] = {}
    for tree in trees:
        aliases = _aliases(tree)
        for cls in ast.walk(tree):
            if isinstance(cls, ast.ClassDef):
                custom, unsafe, children = _shape(cls, aliases)
                if custom:
                    opaque.add(cls.name)
                if unsafe:
                    impure.add(cls.name)
                deps.setdefault(cls.name, set()).update(children)
    for marks in (opaque, impure):
        while (
            extra := {name for name, children in deps.items() if children & marks}
            - marks
        ):
            marks.update(extra)
    return frozenset(opaque), frozenset(impure)


def manual_violations(
    tree: ast.Module,
    shapes: tuple[frozenset[str], frozenset[str]],
) -> set[tuple[int, str]]:
    """Unknown/ORM input to an opaque method is not a proved presentation DTO."""
    local = opaque_shapes((tree,))
    opaque, impure = (a | b for a, b in zip(shapes, local, strict=True))
    aliases = _aliases(tree)
    dtos = {
        cls.name
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef)
        and any(
            isinstance(d, ast.Call)
            and aliases.get(_leaf(d.func), _leaf(d.func)) == "dataclass"
            and any(
                k.arg == "frozen"
                and isinstance(k.value, ast.Constant)
                and k.value.value is True
                for k in d.keywords
            )
            for d in cls.decorator_list
        )
    }

    def closed_dto(expr: ast.expr) -> bool:
        return (
            isinstance(expr, ast.Call)
            and _leaf(expr.func) in dtos
            and all(
                literal_data(v, {}) or closed_dto(v)
                for v in [*expr.args, *(k.value for k in expr.keywords)]
            )
        )

    issues: set[tuple[int, str]] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assigned = definitions(fn)
        for n in ast.walk(fn):
            if not isinstance(n, ast.Call) or (obj := argument(n)) is None:
                continue
            for callee in alternatives(n.func, assigned):
                name = aliases.get(_leaf(callee), _leaf(callee))
                if name in opaque and (
                    name in impure
                    or not (
                        literal_data(obj, assigned)
                        or all(closed_dto(v) for v in alternatives(obj, assigned))
                    )
                    or (
                        isinstance(obj, ast.Name)
                        and sum(
                            isinstance(u, ast.Name)
                            and u.id == obj.id
                            and isinstance(u.ctx, ast.Load)
                            for u in ast.walk(fn)
                        )
                        != 1
                    )
                ):
                    issues.add(
                        (n.lineno, f"unproved manual serializer input for {name}")
                    )
    return issues
