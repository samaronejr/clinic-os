"""Run real HTTP denials without returning payloads or executing the losing query."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.ai.models import AIArtifact, AIInvocation
from django.db import connection
from django.http import HttpResponse
from django.template import Context, Template
from django.test import Client, override_settings
from django.urls import path
from rest_framework import serializers

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest


class _ReachedDriverError(Exception):
    """Trip before the database driver, even on the vulnerable parent."""


class _Category(serializers.CharField):
    def get_attribute(self, instance: AIInvocation) -> str:
        return instance.output.kind


class _Panel(serializers.Serializer[AIInvocation]):
    category = _Category(read_only=True)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "shape", ["json", "joined-scalar", "template", "getattr", "opaque-field"]
)
def test_unreviewed_request_denies_projection_before_response(
    shape: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    row = AIInvocation(id=uuid4())
    artifact = AIArtifact(id=uuid4(), kind="output")
    row.output = artifact
    entered: list[str] = []

    def prevent_query(
        execute: Callable[..., object], sql: str, *args: object
    ) -> object:
        if AIArtifact._meta.db_table in sql:
            raise _ReachedDriverError
        return execute(sql, *args)

    def probe(_: HttpRequest) -> HttpResponse:
        entered.append(shape)
        attribute = "output"
        try:
            operations: dict[str, Callable[[], object]] = {
                "json": lambda: {"category": row.output.kind},
                "joined-scalar": lambda: tuple(
                    AIInvocation.objects.filter(pk=row.pk).values_list(
                        "output__kind", flat=True
                    )
                ),
                "template": lambda: Template("{{ row.output.kind }}").render(
                    Context({"row": row})
                ),
                "getattr": lambda: getattr(row, attribute).kind,
                "opaque-field": lambda: _Panel(row).data,
            }
            operations[shape]()
        except _ReachedDriverError:
            pass
        # Never serialize or reflect the result of an unprotected operation.
        return HttpResponse(status=204)

    with (
        override_settings(ROOT_URLCONF=(path("healthz", probe, name="guard-fixture"),)),
        connection.execute_wrapper(prevent_query),
    ):
        response = Client().get("/healthz")
    assert entered == [shape]
    assert response.status_code == 403, (
        "unreviewed read did not receive a clean refusal"
    )
    assert b"output" not in response.content
    records = [
        record
        for record in caplog.records
        if record.msg == "pending output read denied"
    ]
    assert len(records) == 1
    assert not records[0].args
