"""Audit DRF's bound output fields without dispatching a request or reading a row."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from inspect import getattr_static, isfunction, ismethod, unwrap
from typing import TYPE_CHECKING, Any, NamedTuple

from apps.ai.pending_outputs import PendingOutput, SealedOutput
from django.core.exceptions import FieldDoesNotExist
from django.db import connections
from django.db.models import Model
from django.urls import URLResolver, get_resolver
from django.utils.regex_helper import normalize
from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSetMixin

from ai.pending_serializer_flow import (
    UnresolvedSerializerError,
    manual_outputs,
    pure_method,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.urls import URLPattern
    from django.views import View

type Field = serializers.Field[Any, Any, Any, Any]
type Models = frozenset[type[Model]]
type Serializer = serializers.BaseSerializer[Any]


class _Trace(NamedTuple):
    ancestors: tuple[type, ...] = ()
    literal: bool = False


_ROOT = _Trace()


@dataclass(frozen=True)
class _Capture:
    """Real kwargs from the route matcher, plus a conservative unsampled arm."""

    sample: object


_UNSAMPLED = object()


def _captures(pattern: URLPattern | URLResolver) -> dict[str, _Capture]:
    route = pattern.pattern
    names = route.regex.groupindex
    if not names:
        return {}
    uuid = "00000000-0000-4000-8000-000000000001"
    for template, keys in normalize(route.regex.pattern):
        for token in ("1", "a", uuid):
            values = {
                k: uuid
                if getattr(route.converters.get(k), "regex", "").endswith("{12}")
                else token
                for k in keys
            }
            match = route.match(template % values)
            if match is not None and names.keys() <= match[2].keys():
                return {key: _Capture(match[2][key]) for key in names}
    return dict.fromkeys(names, _Capture(_UNSAMPLED))


def _kwargs(bindings: dict[str, object]) -> Iterator[Mapping[str, object]]:
    concrete = {
        k: v.sample if isinstance(v, _Capture) else v for k, v in bindings.items()
    }
    if any(v is _UNSAMPLED for v in concrete.values()):
        msg = "no concrete URL witness for named capture"
        raise UnresolvedSerializerError(msg)
    yield concrete
    if any(isinstance(v, _Capture) for v in bindings.values()):
        yield _RouteKwargs(bindings)


@dataclass(frozen=True)
class _RouteKwargs(Mapping[str, object]):
    bindings: dict[str, object]

    def __iter__(self) -> Iterator[str]:
        return iter(self.bindings)

    def __len__(self) -> int:
        return len(self.bindings)

    def __contains__(self, key: object) -> bool:
        return key in self.bindings

    def __getitem__(self, key: str) -> object:
        value = self.bindings[key]
        if isinstance(value, _Capture):
            msg = f"serializer selection depends on URL capture {key!r}"
            raise UnresolvedSerializerError(msg)
        return value


@dataclass(frozen=True)
class _MethodOnly:
    """The method is known; fabricating a user or request body would hide a branch."""

    method: str

    def __getattr__(self, attribute: str) -> object:
        msg = f"request.{attribute} is not statically known"
        raise UnresolvedSerializerError(msg)


def _models(value: object) -> Models:
    return (
        frozenset({value})
        if isinstance(value, type) and issubclass(value, Model)
        else frozenset()
    )


def _related(model: type[Model], attr: str) -> Models:
    # Django's reverse query name need not be the attribute DRF traverses
    # (e.g. careproposal vs careproposal_set). Never invoke a model property.
    if attr == "pk":
        return frozenset()
    try:
        field = model._meta.get_field(attr)
    except FieldDoesNotExist:
        reverse = frozenset(
            r.related_model
            for r in model._meta.related_objects
            if r.get_accessor_name() == attr
        )
        if not reverse and getattr_static(model, attr, None) is not None:
            msg = f"unproved model attribute {model.__name__}.{attr}"
            raise UnresolvedSerializerError(msg) from None
        return reverse
    if attr != field.name and attr == getattr(field, "attname", None):
        return frozenset()  # scalar FK id, not the related instance
    return _models(field.related_model)


def _source(field: Field, parents: Models, path: str, issues: set[str]) -> Models:
    for attr in field.source_attrs:
        for model in parents:
            if issubclass(model, (PendingOutput, SealedOutput)):
                issues.add(f"{path} -> {model.__name__}.{attr}")
        parents = frozenset(
            m
            for p in parents
            if not issubclass(p, (PendingOutput, SealedOutput))
            for m in _related(p, attr)
        )
    return parents  # '*' has no source_attrs: the child receives the whole input


def _custom_leaf(field: Field, path: str, *, literal: bool) -> None:
    method = type(field).to_representation
    if not method.__module__.startswith("rest_framework.") and not (
        literal and pure_method(field.to_representation)
    ):
        msg = f"opaque field representation at {path}"
        raise UnresolvedSerializerError(msg)


def _fields(
    field: Field,
    parents: Models,
    path: str,
    issues: set[str],
    trace: _Trace = _ROOT,
) -> None:
    ancestors, literal = trace
    if isinstance(field, serializers.Serializer) and type(field) in ancestors:
        msg = f"recursive serializer at {path}"
        raise UnresolvedSerializerError(msg)
    chain = _Trace((*ancestors, type(field)), literal)
    if isinstance(
        field,
        (serializers.ListSerializer, serializers.ListField, serializers.DictField),
    ):
        if (
            isinstance(field, serializers.ListSerializer)
            and type(field).to_representation
            is not serializers.ListSerializer.to_representation
            and not (literal and pure_method(field.to_representation))
        ):
            msg = f"opaque list representation at {path or '<root>'}"
            raise UnresolvedSerializerError(msg)
        if field.child is None:
            msg = f"missing child at {path}"
            raise UnresolvedSerializerError(msg)
        _fields(field.child, parents, path, issues, chain)
    elif isinstance(field, serializers.Serializer):
        parents |= _models(getattr(getattr(field, "Meta", None), "model", None))
        if type(
            field
        ).to_representation is not serializers.Serializer.to_representation and not (
            literal and not parents and pure_method(field.to_representation)
        ):
            name = type(field).__name__
            msg = f"opaque to_representation on {name} at {path or '<root>'}"
            raise UnresolvedSerializerError(msg)
        for name, bound in field.fields.items():
            child_path = f"{path}.{name}" if path else name
            if isinstance(bound, serializers.SerializerMethodField) and not (
                literal
                and not parents
                and pure_method(getattr(field, bound.method_name))
            ):
                msg = f"opaque method field {child_path} on {type(field).__name__}"
                raise UnresolvedSerializerError(msg)
            reached = _source(bound, parents, child_path, issues)
            _fields(bound, reached, child_path, issues, chain)
    elif isinstance(field, serializers.BaseSerializer):
        msg = f"opaque serializer {type(field).__name__} at {path}"
        raise UnresolvedSerializerError(msg)
    else:
        _custom_leaf(field, path, literal=literal)
        issues.update(
            f"{path} -> {p.__name__}.*"
            for p in parents
            if issubclass(p, (PendingOutput, SealedOutput))
        )


def _as_serializers(value: object) -> Iterator[Serializer]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _as_serializers(item)
    elif isinstance(value, OpenApiResponse):
        yield from _as_serializers(value.response)
    elif isinstance(value, type) and issubclass(value, serializers.BaseSerializer):
        yield value()
    elif isinstance(value, serializers.BaseSerializer):
        yield value
    else:
        msg = f"expected a serializer, got {type(value).__name__}"
        raise UnresolvedSerializerError(msg)


def _manual(
    view: object, action: str, method: str, *, concrete: bool
) -> Iterator[Serializer]:
    # Plain APIViews don't implement get_serializer. Inspect serializer objects
    # referenced by the bound handler, as well as its explicit per-method DTO
    # response contract (some handlers build dicts, not serializer instances).
    handler = getattr(view, action)
    schema_class = getattr(handler, "kwargs", {}).get("schema")
    if schema_class is None:
        if concrete:
            return
        msg = "no output serializer class or manual DTO response contract"
        raise UnresolvedSerializerError(msg)
    if not concrete and (
        getattr(view, "queryset", None) is not None or hasattr(view, "get_queryset")
    ):
        msg = "manual response contract cannot resolve a model-bound serializer"
        raise UnresolvedSerializerError(msg)
    schema = schema_class()
    # Spectacular expands **view.kwargs to ask DRF for a version. Its stock
    # unversioned implementation ignores every value. This is not used for a
    # queryset/serializer selector or an application versioning implementation.
    if (
        isinstance(view, APIView)
        and view.versioning_class is None
        and type(view).determine_version is APIView.determine_version
        and isinstance(view.kwargs, _RouteKwargs)
    ):
        view.kwargs = view.kwargs.bindings.copy()
    schema.view, schema.method = view, method.upper()
    yield from _as_serializers(schema.get_response_serializers())


def _selected(
    view: object, action: str, method: str, *, concrete: bool
) -> Iterator[Serializer]:
    getter = getattr(view, "get_serializer_class", None)
    direct = getattr(view, "serializer_class", None)
    factory = getattr(view, "get_serializer", None)
    many = isinstance(view, ListModelMixin) and action in {"list", "get", "head"}
    if factory is None and (getter is not None or direct is not None):
        # Never fall back to a documented or default class if selection fails.
        cls = getter() if getter is not None else direct
        if not isinstance(cls, type) or not issubclass(cls, serializers.BaseSerializer):
            msg = "serializer selector did not return a serializer class"
            raise UnresolvedSerializerError(msg)
        yield cls(
            many=many, context={"view": view, "request": getattr(view, "request", None)}
        )
    elif factory is not None:
        # Honor list_serializer_class, many_init, get_serializer overrides and
        # the same context used by the generic view's field builder.
        selected = factory(many=True) if many else factory()
        if not isinstance(selected, serializers.BaseSerializer):
            msg = "get_serializer did not return a serializer instance"
            raise UnresolvedSerializerError(msg)
        yield selected
    else:
        yield from _manual(view, action, method, concrete=concrete)


def _inputs(view: object) -> Models:
    query = getattr(view, "queryset", None)
    getter = getattr(view, "get_queryset", None)
    if (
        getter is not None
        and getattr(type(view), "get_queryset", None) is not GenericAPIView.get_queryset
    ):
        query = getter()
    model = _models(getattr(query, "model", None))
    if query is not None and not model:
        msg = "unresolved queryset model"
        raise UnresolvedSerializerError(msg)
    return model


def _routes(
    patterns: Iterable[URLPattern | URLResolver],
    prefix: str = "",
    defaults: Mapping[str, object] | None = None,
) -> Iterator[tuple[str, Callable[..., object], dict[str, object]]]:
    for pattern in patterns:
        path = prefix + str(pattern.pattern)
        bindings = {
            **(defaults or {}),
            **_captures(pattern),
        }
        if isinstance(pattern, URLResolver):
            yield from _routes(
                pattern.url_patterns,
                path,
                {**bindings, **pattern.default_kwargs},
            )
        else:
            yield path, pattern.callback, {**bindings, **pattern.default_args}


def _audit(view: object, action: str, method: str) -> set[str]:
    handler = getattr(view, action) if action else view
    protocol = _uses_serializers(view, type(view))
    issues: set[str] = set()
    concrete = False
    if isfunction(handler) or ismethod(handler):
        # Framework defaults use the actual factory and queryset below; a custom
        # action can use *other* serializers regardless of its view's base.
        fn = unwrap(handler)
        for binding in manual_outputs(fn, strict=protocol, owner=type(view)):
            _fields(
                binding.serializer(many=binding.many),
                binding.models,
                "",
                issues,
                _Trace(literal=binding.literal),
            )
            concrete = True
    if not protocol:
        return issues
    parents = _inputs(view)
    picked = list(_selected(view, action, method, concrete=concrete))
    if not picked and not concrete:
        msg = "no statically resolvable serializer"
        raise UnresolvedSerializerError(msg)
    for serializer in picked:
        _fields(serializer, parents, "", issues)
    return issues


def _routed_actions(
    callback: Callable[..., object], cls: type[View], kwargs: Mapping[str, Any]
) -> Iterator[tuple[str, str]]:
    actions = getattr(callback, "actions", None)
    for method in kwargs.get("http_method_names", cls.http_method_names):
        action = actions.get(method) if actions is not None else method
        if method == "head" and not (action and hasattr(cls, action)):
            action = actions.get("get") if actions is not None else "get"
        if (
            action
            and hasattr(cls, action)
            and getattr_static(cls, action) is not APIView.options
        ):
            yield method, action


def _uses_serializers(target: object, cls: object) -> bool:
    protocol = ("serializer_class", "get_serializer_class", "get_serializer")
    return any(hasattr(target, attr) for attr in protocol) or (
        isinstance(cls, type) and issubclass(cls, APIView)
    )


def _bind_action(view: object, action: str, actions: dict[str, str] | None) -> None:
    if isinstance(view, ViewSetMixin):
        if not actions:
            msg = "missing viewset action map"
            raise UnresolvedSerializerError(msg)
        view.action, view.action_map = action, actions


def _at_route(
    path: str, callback: Callable[..., object], defaults: dict[str, object]
) -> Iterator[str]:
    cls = getattr(callback, "cls", getattr(callback, "view_class", None))
    target = cls or callback
    label = f"{path} {getattr(target, '__qualname__', type(target).__name__)}"
    try:
        if cls is None:
            for issue in sorted(_audit(callback, "", "")):
                yield f"{label}: {issue}"
            return
        kwargs = getattr(
            callback, "initkwargs", getattr(callback, "view_initkwargs", {})
        )
        actions = getattr(callback, "actions", None)
        methods = list(_routed_actions(callback, cls, kwargs))
        if not methods:
            if _uses_serializers(target, cls):
                yield f"{label}: unresolved serializer (no resolved output action)"
            return
        for method, action in methods:
            label = f"{path} {cls.__qualname__}.{action} ({method.upper()})"
            for bound in _kwargs(defaults):
                view = cls(**kwargs)
                _bind_action(view, action, actions)
                vars(view).update(
                    request=_MethodOnly(method.upper()), format_kwarg=None, kwargs=bound
                )
                for issue in sorted(_audit(view, action, method)):
                    yield f"{label}: {issue}"
    except Exception as exc:
        # A constructor, selector or field builder can fail for any reason.
        # Report the route and cause; another route's success cannot cover it.
        msg = f"{label}: unresolved serializer ({type(exc).__name__}: {exc})"
        raise UnresolvedSerializerError(msg) from exc


def resolved_serializer_violations() -> list[str]:
    found: list[str] = []

    def deny_sql(*_args: object) -> None:
        msg = "serializer resolution attempted a database query"
        raise UnresolvedSerializerError(msg)

    with ExitStack() as stack:
        for alias in connections:
            stack.enter_context(connections[alias].execute_wrapper(deny_sql))
        for path, callback, defaults in _routes(get_resolver().url_patterns):
            try:
                found.extend(_at_route(path, callback, defaults))
            except UnresolvedSerializerError as exc:
                found.append(str(exc))
    return found
