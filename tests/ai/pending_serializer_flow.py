"""Inspect output constructors and their actual inputs; never run a view or a getter."""

from __future__ import annotations

import ast
import inspect
import sys
from dataclasses import dataclass, is_dataclass
from functools import lru_cache
from textwrap import dedent
from types import ModuleType
from typing import TYPE_CHECKING, Any

from django.core.exceptions import FieldDoesNotExist
from django.db.models import Model
from rest_framework import serializers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

type Function = ast.FunctionDef | ast.AsyncFunctionDef
type SerializerClass = type[serializers.BaseSerializer[Any]]


class UnresolvedSerializerError(AssertionError):
    """A possible output binding has no finite, proved interpretation."""


@dataclass(frozen=True)
class ManualOutput:
    serializer: SerializerClass
    models: frozenset[type[Model]]
    literal: bool
    many: bool


@lru_cache(maxsize=4096)
def _definition(fn: Callable[..., object]) -> Function:
    tree = ast.parse(dedent(inspect.getsource(fn)))
    if not tree.body or not isinstance(
        tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        msg = "cannot resolve the output handler's source"
        raise UnresolvedSerializerError(msg)
    return tree.body[0]


def definitions(fn: Function) -> dict[str, list[ast.expr]]:
    """Union assignments from all branches; never choose a convenient last write."""
    found: dict[str, list[ast.expr]] = {}
    for stmt in ast.walk(fn):
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(stmt.value)
        elif (
            isinstance(stmt, (ast.AnnAssign, ast.NamedExpr))
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            found.setdefault(stmt.target.id, []).append(stmt.value)
    return found


def alternatives(
    expr: ast.expr,
    assigned: Mapping[str, list[ast.expr]],
    seen: frozenset[str] = frozenset(),
) -> Iterator[ast.expr]:
    if isinstance(expr, ast.Name) and expr.id in assigned:
        if expr.id in seen:
            yield expr
        else:
            for value in assigned[expr.id]:
                yield from alternatives(value, assigned, seen | {expr.id})
    elif isinstance(expr, ast.IfExp):
        for arm in (expr.body, expr.orelse):
            yield from alternatives(arm, assigned, seen)
    else:
        yield expr


def argument(call: ast.Call) -> ast.expr | None:
    return (
        call.args[0]
        if call.args
        else next((kw.value for kw in call.keywords if kw.arg == "instance"), None)
    )


def literal_data(expr: ast.expr, assigned: Mapping[str, list[ast.expr]]) -> bool:
    """Recognize closed literal DTOs, independently of field and model names."""

    def closed(n: ast.AST) -> bool:
        if isinstance(n, ast.Constant):
            return isinstance(n.value, (str, bytes, int, float, bool, type(None)))
        if isinstance(n, ast.Dict):
            return all(k is not None and closed(k) for k in n.keys) and all(
                closed(v) for v in n.values
            )
        return isinstance(n, (ast.Tuple, ast.List, ast.Set)) and all(
            closed(v) for v in n.elts
        )

    return all(closed(value) for value in alternatives(expr, assigned))


def simple_projection(fn: Function) -> bool:
    """Even a literal DTO needs a hook that only projects the given input."""
    body = [
        s
        for s in fn.body
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
    ]
    args = [*fn.args.posonlyargs, *fn.args.args]
    if len(args) != 2 or len(body) != 1 or not isinstance(body[0], ast.Return):
        return False
    value = body[0].value
    return (
        value is not None
        and all(
            isinstance(
                n,
                (
                    ast.Constant,
                    ast.Subscript,
                    ast.Attribute,
                    ast.Dict,
                    ast.List,
                    ast.Tuple,
                    ast.Load,
                ),
            )
            or (isinstance(n, ast.Name) and n.id == args[1].arg)
            for n in ast.walk(value)
        )
        and not any(
            isinstance(n, ast.Attribute) and n.attr.startswith("_")
            for n in ast.walk(value)
        )
    )


def pure_method(method: Callable[..., object]) -> bool:
    return simple_projection(_definition(inspect.unwrap(method)))


def _module_names(fn: object) -> dict[str, object]:
    """Read the defining module's names, never the function's own state."""
    module = inspect.getmodule(fn)
    return dict(vars(module)) if module is not None else {}


def _environment(fn: Callable[..., object]) -> dict[str, object]:
    refs = inspect.getclosurevars(fn)
    return {**_module_names(fn), **refs.globals, **refs.nonlocals}


def _symbol(expr: ast.expr, env: Mapping[str, object]) -> object:
    if isinstance(expr, ast.Name):
        return env.get(expr.id)
    if isinstance(expr, ast.Attribute):
        owner = _symbol(expr.value, env)
        if isinstance(owner, (ModuleType, type)):
            return inspect.getattr_static(owner, expr.attr, None)
    if isinstance(expr, ast.Subscript):
        return _symbol(expr.value, env)
    return None


@lru_cache(maxsize=512)
def _type_imports(module: ModuleType) -> dict[str, object]:
    """Resolve type-only names from already-loaded modules, without eval or imports."""
    names: dict[str, object] = {}
    for n in ast.walk(ast.parse(inspect.getsource(module))):
        if (
            isinstance(n, ast.ImportFrom)
            and n.module
            and (imported := sys.modules.get(n.module))
        ):
            names.update(
                {a.asname or a.name: vars(imported).get(a.name) for a in n.names}
            )
    return names


def _return_type(fn: object) -> object:
    if not inspect.isfunction(fn):
        return None
    value = inspect.signature(fn).return_annotation
    if isinstance(value, str) and value.isidentifier():
        local = _module_names(fn).get(value)
        if local is not None:
            return local
        module = inspect.getmodule(fn)
        return _type_imports(module).get(value) if module is not None else None
    return value


def _frozen_dto(value: object) -> bool:
    return (
        isinstance(value, type)
        and is_dataclass(value)
        and getattr(vars(value).get("__dataclass_params__"), "frozen", False) is True
    )


def _constructed_dto(expr: ast.expr, env: Mapping[str, object]) -> bool:
    if not isinstance(expr, ast.Call) or not _frozen_dto(_symbol(expr.func, env)):
        return False
    cls = _symbol(expr.func, env)
    if not isinstance(cls, type) or not _plain_record(cls):
        return False
    values = [*expr.args, *(kw.value for kw in expr.keywords)]
    return all(literal_data(v, {}) or _constructed_dto(v, env) for v in values)


@lru_cache(maxsize=256)
def _plain_record(cls: type) -> bool:
    """A frozen dataclass may still have an active property or initializer."""
    parsed = ast.parse(dedent(inspect.getsource(cls))).body[0]
    return (
        isinstance(parsed, ast.ClassDef)
        and not parsed.bases
        and all(
            (
                isinstance(line, ast.AnnAssign)
                and (line.value is None or literal_data(line.value, {}))
            )
            or (isinstance(line, ast.Expr) and isinstance(line.value, ast.Constant))
            for line in parsed.body
        )
    )


def _relation_models(model: type[Model], name: str) -> set[type[Model]]:
    try:
        related = model._meta.get_field(name).related_model
    except FieldDoesNotExist:
        return {
            r.related_model
            for r in model._meta.related_objects
            if r.get_accessor_name() == name
        }
    return (
        {related} if isinstance(related, type) and issubclass(related, Model) else set()
    )


def _models(
    expr: ast.expr, env: Mapping[str, object], assigned: Mapping[str, list[ast.expr]]
) -> frozenset[type[Model]]:
    def roots(n: ast.expr, seen: frozenset[str]) -> set[type[Model]]:
        if isinstance(n, ast.Name) and n.id in assigned and n.id not in seen:
            return {m for v in assigned[n.id] for m in roots(v, seen | {n.id})}
        value = _symbol(n, env)
        if isinstance(value, type) and issubclass(value, Model):
            return {value}
        if isinstance(n, ast.Call):
            inferred = _return_type(_symbol(n.func, env))
            if isinstance(inferred, type) and issubclass(inferred, Model):
                return {inferred}
            return roots(n.func, seen)
        if isinstance(n, ast.Attribute):
            models = roots(n.value, seen)
            return models | {
                related
                for model in models
                for related in _relation_models(model, n.attr)
            }
        return {
            m
            for child in ast.iter_child_nodes(n)
            if isinstance(child, ast.expr)
            for m in roots(child, seen)
        }

    return frozenset(roots(expr, frozenset()))


def _writers(fn: Function, name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == name
    ]


def _mapping_rows(
    expr: ast.expr, fn: Function, assigned: Mapping[str, list[ast.expr]]
) -> bool:
    # The ordinary field walker can consume explicitly constructed mappings.
    # Never infer a *literal* DTO for opaque Python methods from a mutable list.
    if not isinstance(expr, ast.Name):
        return False
    vals = list(alternatives(expr, assigned))
    writes = _writers(fn, expr.id)
    if not writes or not all(isinstance(v, ast.List) and not v.elts for v in vals):
        return False
    return all(
        isinstance(n.func, ast.Attribute)
        and n.func.attr == "append"
        and len(n.args) == 1
        and isinstance(n.args[0], ast.Dict)
        and all(isinstance(k, ast.Constant) for k in n.args[0].keys)
        for n in writes
    )


def _binding(
    cls: SerializerClass,
    call: ast.Call,
    fn: Function,
    env: Mapping[str, object],
    assigned: Mapping[str, list[ast.expr]],
) -> ManualOutput:
    expr = argument(call)
    assert expr is not None
    if len(call.args) > 1 or any(
        k.arg not in {"instance", "many"} for k in call.keywords
    ):
        msg = f"unresolved constructor options for {cls.__name__}"
        raise UnresolvedSerializerError(msg)
    many = next(
        (k.value for k in call.keywords if k.arg == "many"), ast.Constant(value=False)
    )
    if not isinstance(many, ast.Constant) or not isinstance(many.value, bool):
        msg = f"unresolved list binding for {cls.__name__}"
        raise UnresolvedSerializerError(msg)
    models: set[type[Model]] = set()
    literal = literal_data(expr, assigned)
    if isinstance(expr, ast.Name):
        # Even a locally initialized literal may have been mutated through an alias.
        literal = (
            literal
            and sum(
                isinstance(n, ast.Name)
                and n.id == expr.id
                and isinstance(n.ctx, ast.Load)
                for n in ast.walk(fn)
            )
            == 1
        )
    values = list(alternatives(expr, assigned))
    dto_literal = bool(values)
    for value in values:
        dto_literal = dto_literal and _constructed_dto(value, env)
        roots = _models(value, env, assigned)
        if roots:
            models.update(roots)
        elif isinstance(value, ast.Call):
            called = _symbol(value.func, env)
            ret = _return_type(called)
            if isinstance(ret, type) and issubclass(ret, Model):
                models.add(ret)
            elif not (_frozen_dto(called) or _frozen_dto(ret)):
                msg = f"unproved manual input for {cls.__name__}"
                raise UnresolvedSerializerError(msg)
        elif not literal and not _mapping_rows(expr, fn, assigned):
            msg = f"unproved manual input for {cls.__name__}"
            raise UnresolvedSerializerError(msg)
    return ManualOutput(
        cls, frozenset(models), (literal or dto_literal) and not models, many.value
    )


def _classes(
    expr: ast.expr, env: Mapping[str, object], assigned: Mapping[str, list[ast.expr]]
) -> Iterator[SerializerClass]:
    for variant in alternatives(expr, assigned):
        obj = _symbol(variant, env)
        if isinstance(obj, type) and issubclass(obj, serializers.BaseSerializer):
            yield obj


def _direct_outputs(
    handler: Callable[..., object], *, strict: bool
) -> Iterator[ManualOutput]:
    """Examine all branches and aliases without invoking handlers or getters."""
    fn = inspect.unwrap(handler)
    env = _environment(fn)
    body = _definition(fn)
    assigned = definitions(body)
    for n in ast.walk(body):
        if isinstance(n, ast.Call) and argument(n) is not None:
            for cls in _classes(n.func, env, assigned):
                yield _binding(cls, n, body, env, assigned)
        if isinstance(n, ast.Attribute) and n.attr in {"data", "to_representation"}:
            if isinstance(n.value, ast.Name) and n.value.id == "request":
                continue
            for variant in alternatives(n.value, assigned):
                if isinstance(variant, ast.Call) and list(
                    _classes(variant.func, env, assigned)
                ):
                    if n.attr == "to_representation" or argument(variant) is None:
                        msg = "manual representation without a proven instance"
                        raise UnresolvedSerializerError(msg)
                elif strict:
                    msg = "cannot resolve manual serializer producing output"
                    raise UnresolvedSerializerError(msg)


@lru_cache(maxsize=4096)
def _callees(
    fn: Callable[..., object], owner: type | None
) -> tuple[Callable[..., object], ...]:
    """Follow callable references, including bound methods and closure wrappers."""
    deps: set[Callable[..., object]] = set()
    env = _environment(fn)
    nonlocals = tuple(inspect.getclosurevars(fn).nonlocals.values())
    if owner is not None:
        env["self"] = owner
        env["cls"] = owner
    body = _definition(fn)
    assigned = definitions(body)
    for n in ast.walk(body):
        if isinstance(n, ast.Call):
            for variant in alternatives(n.func, assigned):
                called = _symbol(variant, env)
                if isinstance(called, (classmethod, staticmethod)):
                    called = called.__func__
                if inspect.isfunction(called):
                    target = inspect.unwrap(called)
                    if (
                        target.__module__.startswith(("apps.", "config."))
                        or target.__module__ == fn.__module__
                        or any(target is value for value in nonlocals)
                    ):
                        deps.add(target)
    return tuple(deps)


def manual_outputs(
    handler: Callable[..., object], *, strict: bool, owner: type | None
) -> Iterator[ManualOutput]:
    """Traverse the static callable graph, never the data path."""
    pending = [inspect.unwrap(handler)]
    seen: set[Callable[..., object]] = set()
    while pending:
        fn = pending.pop()
        if fn in seen:
            continue
        seen.add(fn)
        if fn.__module__.startswith(("django.", "rest_framework.")):
            # Framework decorators may close over the real user-defined handler.
            pending.extend(
                value
                for value in inspect.getclosurevars(fn).nonlocals.values()
                if inspect.isfunction(value)
                and not value.__module__.startswith(("django.", "rest_framework."))
            )
            continue
        yield from _direct_outputs(fn, strict=strict and fn is inspect.unwrap(handler))
        pending.extend(_callees(fn, owner))
