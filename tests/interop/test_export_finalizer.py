"""Drive the finalizer as the actual requester, with real archive bytes staged."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import psycopg
import pytest
from apps.ai.care_coordination import decide_care_item
from apps.ai.migrations._pending_choice_sql import RELATIONS
from apps.interop.export_builder import _claim, write_archive
from apps.interop.migrations import _portable_export_sql
from apps.interop.migrations._export_finalize_sql import _GUARDED
from apps.interop.models import OrganizationExport, OrganizationExportPart
from apps.tenancy.db import tenant_context
from django.db import DatabaseError, connection, transaction
from django.db.models import F
from django.utils import timezone

from ai.pending_admin_cases import care_case
from ehr.test_autosave import as_actor
from interop.support import org_admin
from interop.test_org_export import (
    _archive,
    _files,
    _manage,
    _mounted_archive,
    _receipt,
    _request,
    dispatched,
)
from patient_service_support import runtime_role
from renewal.test_retention import staff_client

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from rbac_fixtures import RbacGraph

__all__ = ("dispatched",)
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("dispatched"),
]


@dataclass(frozen=True)
class Prepared:
    key: UUID
    origins: frozenset[tuple[str, str]]


def _digest(keys: frozenset[tuple[str, str]]) -> str:
    return hashlib.sha256(
        "".join(f"{table}/{key}\n" for table, key in sorted(keys)).encode("ascii")
    ).hexdigest()


def _prepare(g: RbacGraph, admin: UUID, path: Path) -> Prepared:
    request = _request(g, admin)
    with runtime_role():
        scope = _claim(request.export_id, g.organization_a, admin)
        assert scope is not None
        facts, manifest = write_archive(scope, path)
    data = path.read_bytes()
    part_hash = hashlib.sha256(data).hexdigest()
    with runtime_role(), tenant_context(admin, g.organization_a):
        OrganizationExportPart.objects.create(
            organization_id=g.organization_a,
            export_id=request.export_id,
            part=1,
            data=data,
            sha256=part_hash,
            size_bytes=len(data),
            created_at=timezone.now(),
        )
        assert (
            OrganizationExport.objects.filter(pk=request.export_id).update(
                part_count=1,
                archive_bytes=len(data),
                archive_sha256=part_hash,
                manifest_sha256=manifest,
                dataset_count=len(facts.datasets),
                record_count=facts.records,
                attachment_count=len(facts.attachments),
            )
            == 1
        )
    return Prepared(request.export_id, frozenset(facts.pending_origins))


def _finalize(key: UUID, clinic: UUID, digest: str) -> None:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT clinic_app.interop_finalize_export(%s,%s,%s)", [key, clinic, digest]
        )


def _refusal(key: UUID, clinic: UUID, digest: str) -> tuple[str, str | None]:
    with pytest.raises(DatabaseError) as captured, transaction.atomic():
        _finalize(key, clinic, digest)
    cause = captured.value.__cause__
    assert isinstance(cause, psycopg.errors.InsufficientPrivilege)
    assert cause.sqlstate is not None
    return cause.sqlstate, cause.diag.message_primary


def test_finalizer_has_identical_wrong_clinic_unknown_and_repeat_denials(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    g = rbac_graph
    admin = org_admin(g)
    job = _prepare(g, admin, tmp_path / "source.zip")
    digest = _digest(job.origins)
    with runtime_role(), tenant_context(admin, g.organization_a):
        wrong = _refusal(job.key, g.clinic_b, digest)
        unknown = _refusal(uuid4(), g.clinic_a, digest)
        # The original column grant is unchanged, but a runtime caller cannot
        # substitute its own ready transition for the checked resolver.
        with pytest.raises(DatabaseError), transaction.atomic():
            OrganizationExport.objects.filter(pk=job.key).update(
                state="ready", revision=F("revision") + 1
            )
        assert OrganizationExport.objects.get(pk=job.key).state == "building"
        _finalize(job.key, g.clinic_a, digest)
        repeat = _refusal(job.key, g.clinic_a, digest)
        assert wrong == unknown == repeat == ("42501", "interop export denied")
        assert OrganizationExport.objects.get(pk=job.key).revision == 3
    assert (
        _archive(g, admin, _receipt(g, admin, job.key))
        == (tmp_path / "source.zip").read_bytes()
    )


@pytest.mark.parametrize("refuse_during", [False, True], ids=["excluded", "in-flight"])
def test_finalizer_refuses_excluded_or_subsequently_withdrawn_origin(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    synthetic_secret_backend: Path,
    refuse_during: bool,
) -> None:
    g = rbac_graph
    case = care_case(g, monkeypatch, synthetic_secret_backend)
    assert all(case.displays(hx) for hx in (False, True))
    if not refuse_during:
        case.change_choice()
    admin = org_admin(g)
    job = _prepare(g, admin, tmp_path / "source.zip")
    care_keys = frozenset((case.relation, key) for key in case.keys)
    assert care_keys.isdisjoint(job.origins)
    if refuse_during:
        case.change_choice()
    with runtime_role(), tenant_context(admin, g.organization_a):
        assert _refusal(job.key, g.clinic_a, _digest(job.origins | care_keys)) == (
            "42501",
            "interop export denied",
        )
        current = OrganizationExport.objects.get(pk=job.key)
        assert current.state == "building"
        assert current.pending_origins is None
        _finalize(job.key, g.clinic_a, _digest(job.origins))
        current.refresh_from_db()
        assert current.state == "ready"
        assert current.build_origins is None
        assert current.pending_origins == []


def test_portable_trigger_partitions_every_protected_relation() -> None:
    decided = set(_portable_export_sql.DECIDED)
    withheld = _portable_export_sql.WITHHELD
    assert len(decided) == len(withheld) == 7
    assert decided.isdisjoint(withheld)
    assert decided | withheld == set(RELATIONS)


def test_decision_predicates_keep_only_human_keys_across_all_seven_arms() -> None:
    # Every synthetic row is choice-visible. Exercise the SQL predicate itself:
    # current consent alone (old claim) and dropping an arm each change the set.
    inventory = {
        "ai_careproposal": ("accepted-state", "approved-state", "rejected-state"),
        "ai_extractioncandidate": ("confirmed-status", "rejected-status"),
        "scribe_transcriptsegment": ("reviewed-text", "parent-final"),
        "scribe_transcriptversion": ("final-state", "corrected-text", "relabeled-text"),
        "ai_frontdeskturn": ("human-reply",),
        "comms_suggestedreply": ("rejected-state", "accepted-state"),
        "analytics_analystreview": ("human-review",),
    }
    with connection.cursor() as cur:
        for relation, wanted in inventory.items():
            predicate = _portable_export_sql.DECIDED[relation].replace(
                "clinic_app.scribe_transcriptversion", "versions"
            )
            # Fixed SQL fixtures, no value or identifier from a caller.
            query = """
              WITH versions(id,organization_id,state) AS (
                VALUES (1,1,'final'),(2,1,'draft'),(3,2,'final')
              ), candidates AS (
                SELECT * FROM (VALUES
                  ('accepted-state','accepted','pending',false,2,'raw',NULL),
                  ('approved-state','approved','pending',false,2,'raw',NULL),
                  ('rejected-state','rejected','pending',false,2,'raw',NULL),
                  ('confirmed-status','proposed','confirmed',false,2,'raw',NULL),
                  ('rejected-status','proposed','rejected',false,2,'raw',NULL),
                  ('reviewed-text','proposed','pending',true,2,'raw',NULL),
                  ('parent-final','proposed','pending',false,1,'raw',NULL),
                  ('foreign-parent','proposed','pending',false,3,'raw',NULL),
                  ('final-state','final','pending',false,2,'raw',NULL),
                  ('corrected-text','proposed','pending',false,2,'corrected',NULL),
                  ('relabeled-text','proposed','pending',false,2,'speaker_relabeled',NULL),
                  ('human-reply','proposed','pending',false,2,'raw',1),
                  ('human-review','proposed','pending',false,2,'raw',NULL),
                  ('never-decided','proposed','pending',false,2,'raw',NULL)
                ) AS value(
                  label,state,status,text_reviewed,version_id,mutation,reply_id
                )
                WHERE label=ANY(%s)
              )
              SELECT label FROM (SELECT *,1 AS organization_id FROM candidates) t
              WHERE __DECISION__
            """
            candidates = list(wanted)
            # Every analyst review row is a decision; non-review output lives
            # in a separate relation (covered by the partition oracle).
            if relation != "analytics_analystreview":
                candidates += ["never-decided", "foreign-parent"]
            statement = query.replace("__DECISION__", predicate)
            cur.execute(statement, [candidates])
            assert {row[0] for row in cur.fetchall()} == set(wanted)
            for mutation in ("false", "true"):
                cur.execute(query.replace("__DECISION__", mutation), [candidates])
                observed = {row[0] for row in cur.fetchall()}
                if relation != "analytics_analystreview" or mutation == "false":
                    assert observed != set(wanted)


@contextmanager
def _legacy_guard() -> Iterator[None]:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT pg_get_functiondef("
            "'clinic_app.interop_partner_guard()'::regprocedure)"
        )
        current = str(cur.fetchone()[0])

    def install(body: str) -> None:
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SET LOCAL ROLE clinic_resolver")
            cur.execute(body)

    install(_GUARDED)
    try:
        yield
    finally:
        install(current)


def test_stale_pending_bytes_stay_denied_after_the_same_key_is_decided(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    synthetic_secret_backend: Path,
) -> None:
    g = rbac_graph
    case = care_case(g, monkeypatch, synthetic_secret_backend)
    assert all(case.displays(hx) for hx in (False, True))
    admin = org_admin(g)
    path = tmp_path / "historical.zip"
    with _legacy_guard():
        legacy = _prepare(g, admin, path)
        keys = {(case.relation, item) for item in case.keys}
        assert keys <= legacy.origins
        with runtime_role(), tenant_context(admin, g.organization_a):
            _finalize(legacy.key, g.clinic_a, _digest(legacy.origins))
            receipt = OrganizationExport.objects.get(pk=legacy.key)
            assert receipt.state == "ready"
            assert receipt.pending_origins
    relation = f"data/{case.relation}"
    file = f"{relation}.jsonl"
    old_rows = [
        json.loads(line) for line in _files(path.read_bytes())[file].splitlines()
    ]
    old = next(row for row in old_rows if row["id"] in case.keys)
    assert old["state"] == "pending"
    with as_actor(g, g.physician):
        decide_care_item(
            clinic_id=g.clinic_a,
            item_id=UUID(old["id"]),
            decision="reject",
            expected_revision=old["revision"],
        )
    case.change_choice()
    with staff_client(admin) as http:
        refused = _manage(
            http, "exports.download", g.clinic_a, export_id=str(legacy.key), part=1
        )
        assert (refused.status_code, refused.json()) == (403, {"code": "not_available"})
        assert "Content-Disposition" not in refused.headers
        assert not any(h.startswith("X-Export-") for h in refused.headers)
    _, fresh = _mounted_archive(g, admin)
    (row,) = [json.loads(line) for line in _files(fresh)[file].splitlines()]
    assert (row["id"], row["state"]) == (old["id"], "rejected")


def test_guard_migration_reverses_and_refuses_an_inflight_build(
    rbac_graph: RbacGraph,
) -> None:
    def definition() -> str:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT pg_get_functiondef("
                "'clinic_app.interop_partner_guard()'::regprocedure)"
            )
            return str(cur.fetchone()[0])

    original = definition()
    assert "ai_extractioncandidate" in original
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute(_portable_export_sql.REVERSE)
        assert definition() != original
        cur.execute(_portable_export_sql.FORWARD)
        assert definition() == original
    admin = org_admin(rbac_graph)
    request = _request(rbac_graph, admin)
    with runtime_role():
        assert _claim(request.export_id, rbac_graph.organization_a, admin) is not None
    with (
        pytest.raises(DatabaseError) as captured,
        transaction.atomic(),
        connection.cursor() as cur,
    ):
        cur.execute(_portable_export_sql.FORWARD)
    cause = captured.value.__cause__
    assert isinstance(cause, psycopg.errors.ObjectNotInPrerequisiteState)
    assert definition() == original
