"""Every deployed resolver leaf gets an actual synthetic request, not a source scan."""

from __future__ import annotations

import base64
import json
from collections import Counter
from dataclasses import dataclass, replace
from inspect import getclosurevars
from types import FunctionType
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from apps.ai.adapters import SyntheticProvider
from apps.ai.models import AIArtifact
from apps.core.integration import execute_operation
from apps.tenancy.db import tenant_context
from django.test import Client, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse
from django.urls.converters import IntConverter, StringConverter, UUIDConverter

from ai.support import enqueue, seed
from ai.test_care_views import _client
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from apps.ai.contracts import ProviderRequest, ProviderResult

    from rbac_fixtures import RbacGraph


@dataclass(frozen=True)
class Leaf:
    name: str
    pattern: URLPattern
    args: dict[str, object]


def _sample(key: str, converter: object, clinic: UUID) -> object:
    if key == "kind":
        return "Users"
    if key == "resource_id":
        return str(uuid4())  # SCIM's fixed, independently authenticated UUID4 grammar.
    if isinstance(converter, UUIDConverter):
        return clinic if key == "clinic_id" else uuid4()
    if isinstance(converter, IntConverter):
        return 1
    if isinstance(converter, StringConverter):
        return "2031-01-05" if key == "day" else "synthetic"
    pytest.fail(f"Uninspected resolver parameter: {key}")


def _leaves(
    resolver: URLResolver,
    clinic: UUID,
    prefix: str = "",
    inherited: dict[str, object] | None = None,
) -> Iterator[Leaf]:
    for entry in resolver.url_patterns:
        args = dict(inherited or {})
        for key in entry.pattern.regex.groupindex:
            args[key] = _sample(key, entry.pattern.converters.get(key), clinic)
        if isinstance(entry, URLResolver):
            yield from _leaves(
                entry,
                clinic,
                prefix + (entry.namespace + ":" if entry.namespace else ""),
                args,
            )
        else:
            assert isinstance(entry, URLPattern)
            assert entry.name is not None
            yield Leaf(prefix + entry.name, entry, args)


def _method(leaf: Leaf) -> str:
    if leaf.pattern.default_args.get("search"):
        return "POST"
    view: object = leaf.pattern.callback
    while isinstance(view, FunctionType):
        methods = getclosurevars(view).nonlocals.get("request_method_list")
        if isinstance(methods, (tuple, list)) and methods:
            return "GET" if "GET" in methods else str(methods[0])
        cls = getattr(view, "cls", None)
        if cls is not None:
            for verb in ("get", "post", "put", "patch", "delete"):
                if hasattr(cls, verb):
                    return verb.upper()
        view = getattr(view, "__wrapped__", None)
    return "GET"


@pytest.mark.django_db(transaction=True)
def test_every_resolver_leaf_omits_unaccepted_artifact(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    graph = rbac_graph
    marker = "SYNTHETIC-UNACCEPTED-" + uuid4().hex
    original = SyntheticProvider.complete

    def marked(
        provider: SyntheticProvider, *, request: ProviderRequest
    ) -> ProviderResult:
        return replace(original(provider, request=request), content=marker)

    monkeypatch.setattr(SyntheticProvider, "complete", marked)
    job = enqueue(seed(graph, monkeypatch))
    assert job.operation_id is not None
    with runtime_role():
        assert execute_operation(job.operation_id) == "succeeded"
    with runtime_role(), tenant_context(graph.shared_user, graph.organization_a):
        out = AIArtifact.objects.get(invocation_id=job.invocation_id, kind="output")
        assert out.content == marker
    expected = marker.encode()
    staff = _client(graph.shared_user, "receptionist")
    reached: dict[str, int] = {}
    for urlconf in ("config.urls", "config.urls_realtime"):
        # Exercise the realtime handler's input denial, not the deployment's
        # disabled-feature 503. An empty request never issues a ticket.
        with override_settings(ROOT_URLCONF=urlconf, REALTIME_ENABLED=True):
            leaves = tuple(_leaves(get_resolver(), graph.clinic_a))
            for leaf in leaves:
                label = urlconf + ":" + leaf.name
                assert label not in reached, label
                url = reverse(leaf.name, kwargs=leaf.args)
                match = resolve(url)
                assert match.func is leaf.pattern.callback, label
                assert match.view_name == leaf.name, label
                # Auth callbacks and logout must not modify the test's staff
                # session for subsequent clinical routes.
                client = Client() if url.startswith(("/auth/", "/patient/")) else staff
                verb = _method(leaf)
                csrf = client.cookies.get("csrftoken")
                headers = {"X-CSRFToken": csrf.value} if csrf is not None else {}
                with runtime_role():
                    response = client.generic(verb, url, headers=headers)
                assert response.status_code < 500, (label, verb, response.status_code)
                assert not response.streaming, label
                wire = response.content + response.serialize_headers()
                # Never put the body or protected value into failure output.
                assert not any(
                    m in wire for m in (expected, base64.b64encode(expected))
                ), label
                reached[label] = response.status_code
            assert {urlconf + ":" + leaf.name for leaf in leaves} == {
                key for key in reached if key.startswith(urlconf + ":")
            }
    assert 200 in reached.values()
    record_property("resolved_requests", json.dumps(reached, sort_keys=True))
    record_property(
        "response_status_counts", json.dumps(Counter(reached.values()), sort_keys=True)
    )
