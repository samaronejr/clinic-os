"""A human rejection is portable; the rejected machine proposal is not."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from typing import TYPE_CHECKING

import pytest
from apps.ai.extraction import candidate_data, review_extraction
from apps.ai.models import ExtractionCandidateRecord
from apps.ai.pending_outputs import key
from apps.interop.export_registry import datasets
from apps.interop.models import OrganizationExport
from apps.orders.models import ResultObservation
from apps.tenancy.db import tenant_context

from ai.chart_consent_support import accept_ai
from ai.pending_display_support import withdraw
from ai.test_extraction_runtime import extracted_job
from ehr.test_autosave import as_actor
from interop.support import org_admin
from interop.test_org_export import _files, _mounted_archive, dispatched
from orders.support import ordered
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

__all__ = ("dispatched",)
pytestmark = pytest.mark.django_db(transaction=True)


def _row(data: bytes, fmt: str, key: str) -> dict[str, object]:
    rows = (
        [json.loads(line) for line in data.splitlines()]
        if fmt == "jsonl"
        else list(csv.DictReader(io.StringIO(data.decode())))
    )
    (match,) = [row for row in rows if row["id"] == key]
    assert isinstance(match, dict)
    return dict(match)


@pytest.mark.parametrize("fmt", ["jsonl", "csv"])
def test_fresh_export_keeps_rejection_not_generated_payload(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    dispatched: list[dict[str, object]],
    fmt: str,
) -> None:
    graph = rbac_graph
    world = ordered(graph)
    patient, receipt = accept_ai(graph, world.enrollment)
    job = extracted_job(graph, monkeypatch, world=world)
    with as_actor(graph, graph.physician):
        filed, discarded, *_ = job.candidates.order_by("position")
        filed_id, discard_key, job_id = filed.pk, key(discarded), job.pk
        rejected_id = str(discard_key.pk)
        assert candidate_data(
            discard_key, clinic_id=graph.clinic_a, job_id=job_id
        ).raw_text
        observation = review_extraction(
            clinic_id=graph.clinic_a,
            candidate_id=filed_id,
            decision="confirmed",
            manual_unit="mg/dL",
        )
        assert observation is not None
        assert (
            review_extraction(
                clinic_id=graph.clinic_a,
                candidate_id=discard_key.pk,
                decision="rejected",
            )
            is None
        )
    withdraw(patient, receipt)
    admin = org_admin(graph)
    export_id, archive = _mounted_archive(graph, admin)
    files = _files(archive)
    with runtime_role(), tenant_context(admin, graph.organization_a):
        assert OrganizationExport.objects.get(pk=export_id).pending_origins == []
    names = {d.relation for d in datasets()}
    candidate, result = (
        ExtractionCandidateRecord._meta.db_table,
        ResultObservation._meta.db_table,
    )
    assert {candidate, result} <= names
    candidate_bytes = files[f"data/{candidate}.{fmt}"]
    rows = (
        [json.loads(line) for line in candidate_bytes.splitlines()]
        if fmt == "jsonl"
        else list(csv.DictReader(io.StringIO(candidate_bytes.decode())))
    )
    assert {row["id"] for row in rows} == {str(filed_id), rejected_id}
    assert all(not row.get("payload") for row in rows)
    keys = sorted((str(filed_id), rejected_id))
    serialized = "".join(f"{candidate}/{key}\n" for key in keys).encode()
    assert json.loads(files["manifest.json"])["decided_origins"] == {
        "count": 2,
        "sha256": hashlib.sha256(serialized).hexdigest(),
    }
    record = _row(files[f"data/{candidate}.{fmt}"], fmt, rejected_id)
    assert record["status"] == "rejected"
    assert record["reviewed_by_id"] == str(graph.physician)
    assert record["reviewed_at"]
    positive = _row(files[f"data/{result}.{fmt}"], fmt, str(observation))
    source = positive["source"]
    if isinstance(source, str):
        source = json.loads(source)
    assert isinstance(source, dict)
    assert source["unit"] == "mg/dL"
    assert record.get("payload") in (None, "")
