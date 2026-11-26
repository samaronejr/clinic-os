"""Undispatched, SQL-blocked bindings through independent route and source checks."""

from __future__ import annotations

import importlib
import sys
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

import pytest
from django.db import connections
from django.test import override_settings
from django.urls import include, path, resolve

from ai import test_pending_output_structure as structure
from ai.pending_boundary_inventory import inventory, violations
from ai.pending_serializer_routes import resolved_serializer_violations

if TYPE_CHECKING:
    from pathlib import Path

HEADER = """
from dataclasses import dataclass
from apps.ai.models import AIInvocation
from rest_framework import serializers
from rest_framework.views import APIView
from rest_framework.response import Response
@dataclass(frozen=True)
class PublicOutput:
    kind: str
@dataclass(frozen=True)
class PublicRow:
    output: PublicOutput
"""
METHOD = """
class Panel(serializers.Serializer):
    category = serializers.SerializerMethodField()
    def get_category(self, obj):
        return obj.output.kind
"""
NESTED = """
class Child(serializers.Serializer):
    category = serializers.SerializerMethodField()
    def get_category(self, obj):
        return obj.kind
class Panel(serializers.Serializer):
    output = Child()
"""
REPRESENTATION = """
class Panel(serializers.Serializer):
    def to_representation(self, obj):
        return {"category": obj.output.kind}
"""
VIEW = """
class Probe(APIView):
    def get(self, request, pk):
        row = INPUT
        return Response(Panel(row).data)
"""
PUBLIC = 'PublicRow(output=PublicOutput(kind="fixture"))'
# The queryset is empty even if someone accidentally calls this synthetic
# declaration; the inspection below forbids SQL and never dispatches a request.
MODEL = "AIInvocation.objects.none().first()"
SHAPES = {"method": METHOD, "nested": NESTED, "representation": REPRESENTATION}


def _no_sql(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401 - Django SQL tripwire
    pytest.fail("serializer inspection attempted SQL")


@pytest.mark.parametrize("shape", SHAPES)
def test_source_guard_rejects_manual_model_input(shape: str) -> None:
    def check(value: str) -> set[tuple[int, str]]:
        return violations(
            HEADER + SHAPES[shape] + VIEW.replace("INPUT", value), inventory()
        )

    assert not check(PUBLIC)
    assert check(MODEL), "source guard accepted an opaque manual model binding"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("raw", [False, True], ids=["dto", "model"])
def test_mounted_manual_output_is_checked_without_dispatch(
    shape: str, raw: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "r9_disposable_" + shape + ("_raw" if raw else "_dto")
    source = HEADER + SHAPES[shape] + VIEW.replace("INPUT", MODEL if raw else PUBLIC)
    _ = (tmp_path / (module + ".py")).write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        view = importlib.import_module(module).Probe
        routes = (path("audit/", include([path("<int:pk>/", view.as_view())])),)
        with ExitStack() as stack:
            for alias in connections:
                stack.enter_context(connections[alias].execute_wrapper(_no_sql))
            stack.enter_context(override_settings(ROOT_URLCONF=routes))
            match = resolve("/audit/7/")
            assert match.kwargs == {"pk": 7}
            assert vars(match.func)["view_class"] is view
            issues = resolved_serializer_violations()
            if raw:
                assert issues, "route guard accepted an opaque manual model binding"
                assert any("Probe.get (GET)" in issue for issue in issues)
                with pytest.raises(AssertionError, match=r"Probe\.get"):
                    structure.test_pending_models_have_only_one_data_access_boundary()
            else:
                assert issues == []
    finally:
        sys.modules.pop(module, None)
