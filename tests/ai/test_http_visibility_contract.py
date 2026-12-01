"""Request-scope invariants independent of serializer and URL spelling."""

from __future__ import annotations

from contextvars import copy_context
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.ai import request_scope
from apps.ai.models import AIArtifact
from apps.ai.pending_access import PendingReadOutsideVisibilityError
from apps.ai.pending_outputs import PendingOutput, SealedOutput
from apps.ai.revenue_views import revenue_cycle_page
from apps.tenancy.db import tenant_context
from apps.tenancy.models import TenantProbe
from django.apps import apps
from django.http import HttpResponse, StreamingHttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path, resolve, reverse

from identity.test_tenant_middleware import _runtime_role, _seed_session

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.http import HttpRequest

    from conftest import TenantGraph


def test_each_pending_model_denies_cached_fields_in_a_request() -> None:
    seen: set[str] = set()
    protected = [
        model
        for model in apps.get_models()
        if issubclass(model, (PendingOutput, SealedOutput))
    ]
    for model in protected:
        row = model(pk=uuid4())
        with (
            request_scope.restricted_scope(),
            pytest.raises(PendingReadOutsideVisibilityError),
        ):
            _ = row.pk
        seen.add(model._meta.label_lower)
    assert seen == {model._meta.label_lower for model in protected}
    assert "ai.aiartifact" in seen


def test_spoofed_name_cannot_acquire_clinic_or_reenable_an_ended_context() -> None:
    clinic_id = uuid4()
    request = RequestFactory().get(reverse("ai:revenue-cycle", args=[clinic_id]))
    request.resolver_match = resolve(request.path_info)
    row = AIArtifact(pk=uuid4())
    with request_scope.restricted_scope() as scope:
        request_scope.bind_view(request, lambda: None, {"clinic_id": clinic_id})
        assert scope.access == "denied"
        request_scope.bind_view(request, revenue_cycle_page, {"clinic_id": clinic_id})
        assert str(scope.access) == "review"
        assert scope.clinic == clinic_id
        saved = copy_context()
        # Being a reviewed route does not authorize an unissued instance.
        with pytest.raises(PendingReadOutsideVisibilityError):
            _ = row.kind
    with pytest.raises(PendingReadOutsideVisibilityError):
        saved.run(getattr, row, "kind")


@pytest.mark.django_db(transaction=True)
def test_caught_refusal_rolls_back_the_tenant_work_and_cannot_return_bytes(
    tenant_graph: TenantGraph,
) -> None:
    graph = tenant_graph
    marker = "synthetic-pending-rollback-" + uuid4().hex

    def writes_then_catches(request: HttpRequest) -> HttpResponse:
        TenantProbe.objects.create(organization_id=graph.organization_a, label=marker)
        try:
            _ = AIArtifact.objects.values("kind").first()
        except PendingReadOutsideVisibilityError:
            return HttpResponse(marker)
        pytest.fail("protected scalar query executed")

    with override_settings(
        ROOT_URLCONF=(path("authorized/", writes_then_catches, name="probe"),)
    ):
        client = Client()
        _seed_session(client, graph, graph.organization_a)
        with _runtime_role():
            response = client.get("/authorized/")
        assert response.status_code == 403
        assert response.content == b""
        assert "no-store" in response.headers["Cache-Control"]
        with _runtime_role(), tenant_context(graph.user_a, graph.organization_a):
            # A role with no tenant could see an empty table even on a broken
            # rollback. Prove this observer can see the original tenant fixture.
            assert TenantProbe.objects.filter(label="probe-a").exists()
            assert not TenantProbe.objects.filter(label=marker).exists()


@pytest.mark.django_db(transaction=True)
def test_unreviewed_stream_denied_before_first_byte() -> None:
    visited: list[bool] = []

    def chunks() -> Iterator[bytes]:
        visited.append(True)
        yield b"synthetic"

    def deferred(_: HttpRequest) -> StreamingHttpResponse:
        return StreamingHttpResponse(chunks())

    with override_settings(
        ROOT_URLCONF=(path("healthz", deferred, name="probe-stream"),)
    ):
        response = Client().get("/healthz")
    assert response.status_code == 403
    assert not response.streaming
    assert not visited
