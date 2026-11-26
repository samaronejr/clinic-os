"""Check the actual handler even when the view declares another serializer."""

from __future__ import annotations

import importlib
import sys
from contextlib import ExitStack
from typing import TYPE_CHECKING

import pytest
from django.db import connections
from django.test import override_settings
from django.urls import path, resolve

from ai.pending_serializer_routes import resolved_serializer_violations
from ai.test_manual_serializer_provenance import HEADER, METHOD, MODEL, _no_sql

if TYPE_CHECKING:
    from pathlib import Path

_FUNCTION = """
from rest_framework.decorators import api_view
@api_view(["GET"])
def endpoint(request, pk):
    return make_response()
"""
_DJANGO = """
from django.views import View
class Details(View):
    def get(self, request, pk):
        return make_response()
endpoint = Details.as_view()
"""
_GENERIC = """
from rest_framework.generics import GenericAPIView
class Empty(serializers.Serializer):
    label = serializers.CharField()
class Details(GenericAPIView):
    serializer_class = Empty
    def get(self, request, pk):
        return self.preview()
    def preview(self):
        return make_response()
endpoint = Details.as_view()
"""


@pytest.mark.parametrize(
    "adapter", [_FUNCTION, _DJANGO, _GENERIC], ids=["function", "django", "generic"]
)
def test_helper_output_cannot_hide_behind_another_view_type(
    adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "r9_disposable_delegation"
    helper = f"""
def make_response():
    selected = {MODEL}
    alias = Panel
    serializer = alias(instance=selected)
    return Response(serializer.data)
"""
    _ = (tmp_path / (name + ".py")).write_text(HEADER + METHOD + helper + adapter)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        endpoint = importlib.import_module(name).endpoint
        with ExitStack() as stack:
            for alias in connections:
                stack.enter_context(connections[alias].execute_wrapper(_no_sql))
            stack.enter_context(
                override_settings(ROOT_URLCONF=(path("detail/<int:pk>/", endpoint),))
            )
            assert resolve("/detail/7/").func is endpoint
            issues = resolved_serializer_violations()
            assert any("opaque method field category" in issue for issue in issues)
    finally:
        sys.modules.pop(name, None)
