"""Physician-authored, append-only history; never inferred absence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import BooleanField, F, Func

from apps.audit.services import record_phase1_event
from apps.ehr.models import Allergy, Encounter, HistoryAssessment, Problem
from apps.ehr.services import (
    ClinicalAccessDeniedError,
    ClinicalConflictError,
    _denied,
    decided,
)
from apps.identity.current_context import (
    CurrentActorError,
    require_current_actor_clinic_roles,
)
from apps.identity.models import UserClinicRole
from apps.intake.alias_access import patient_alias_set

if TYPE_CHECKING:
    from uuid import UUID


MAX_REASON = 255
MAX_DESCRIPTION = 1000


@dataclass(frozen=True)
class HistoryChange:
    """Bounded user input for one category revision."""

    kind: str
    expected_revision: int
    state: str
    description: str
    status: str
    reason: str
    entry_id: UUID | None = None


@dataclass(frozen=True)
class HistoryContext:
    """Current category plus exact retained versions and provenance."""

    kind: str
    label: str
    state: str
    state_label: str
    revision: int
    entries: list[Problem | Allergy]
    versions: list[Problem | Allergy]
    assessments: list[HistoryAssessment]
    can_write: bool


def authorize_history(
    clinic_id: UUID, encounter_id: UUID, *, write: bool = False
) -> Encounter:
    """Recheck canonical role and care relationship on every request, including POST."""
    encounter = Encounter.objects.filter(pk=encounter_id, clinic_id=clinic_id).first()
    if encounter is None:
        raise ClinicalAccessDeniedError
    try:
        require_current_actor_clinic_roles(clinic_id, (UserClinicRole.Role.PHYSICIAN,))
    except CurrentActorError:
        _denied(clinic_id, encounter_id, "role_denied")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT clinic_app.ehr_assigned(%s), clinic_app.ehr_history_care(%s)",
            [encounter_id, encounter_id],
        )
        assigned, care = cursor.fetchone() or (False, False)
    if not care or (write and not assigned):
        _denied(
            clinic_id, encounter_id, "not_assigned" if write else "no_care_relationship"
        )
    return encounter


def _model(kind: str) -> type[Problem | Allergy]:
    if kind not in HistoryAssessment.Kind.values:
        message = "Categoria inválida."
        raise ValidationError(message)
    return Problem if kind == "problem" else Allergy


def _context(encounter: Encounter, kind: str) -> HistoryContext:
    model = _model(kind)
    aliases = patient_alias_set(
        clinic_id=encounter.clinic_id, patient_id=encounter.patient_id
    )
    assessments = list(
        HistoryAssessment.objects.filter(
            clinic_id=encounter.clinic_id,
            patient_id__in=aliases.patient_ids,
            kind=kind,
        ).order_by("-revision")
    )
    versions: list[Problem | Allergy] = list(
        model.objects.filter(
            assessment__clinic_id=encounter.clinic_id,
            assessment__patient_id__in=aliases.patient_ids,
        )
        .select_related("assessment")
        .order_by("-assessment__revision")
    )
    current: dict[UUID, Problem | Allergy] = {}
    for version in versions:
        current.setdefault(version.entry_id, version)
    # Writes keep the current patient's own revision stream, not another
    # historical identity's counter. Its retained versions still render below.
    latest = next(
        (row for row in assessments if row.patient_id == encounter.patient_id), None
    )
    state = latest.state if latest else "not_assessed"
    entries = list(current.values())
    if any(entry.status == "active" for entry in entries):
        # The state speaks for the person. The assessment of one merged record says
        # nothing against an active entry of another one.
        state = "documented"
    with connection.cursor() as cursor:
        cursor.execute("SELECT clinic_app.ehr_assigned(%s)", [encounter.pk])
        can_write = bool(cursor.fetchone()[0])
    return HistoryContext(
        kind,
        str(HistoryAssessment.Kind(kind).label),
        state,
        str(HistoryAssessment.State(state).label),
        latest.revision if latest else 0,
        entries,
        versions,
        assessments,
        can_write,
    )


def entry_encounter(encounter: Encounter, kind: str, entry_id: UUID) -> UUID | None:
    """Return the encounter of an entry's current version, reads only.

    Callers decide write authority for that encounter before the audited
    ``read_history``, so an edit refusal never follows a history-view row.
    """
    context = _context(encounter, kind)
    entry = next((e for e in context.entries if e.entry_id == entry_id), None)
    return None if entry is None else entry.assessment.encounter_id


def history_encounter(*, clinic_id: UUID, patient_ids: tuple[UUID, ...]) -> UUID | None:
    """Return the visit through which this actor may read the patient's history.

    ``patient_ids`` is the patient's authorized lineage. The right is one for the
    whole lineage in the clinic, so the newest visit answers for all of them.
    ``read_history`` checks it again and audits the read; a page that only asks
    whether there is something to read is no denied access.
    """
    newest = (
        Encounter.objects.filter(clinic_id=clinic_id, patient_id__in=patient_ids)
        .annotate(
            care=Func(
                F("pk"),
                function="clinic_app.ehr_history_care",
                output_field=BooleanField(),
            )
        )
        .order_by("-created_at", "pk")
        .values_list("pk", "care")
        .first()
    )
    return newest[0] if newest is not None and newest[1] else None


def read_history(*, clinic_id: UUID, encounter_id: UUID, kind: str) -> HistoryContext:
    """Audit clinical reads before materializing current and historical values."""
    encounter = authorize_history(clinic_id, encounter_id)
    record_phase1_event(
        "ehr.history.viewed", clinic_id=clinic_id, affected_record_id=encounter_id
    )
    return _context(encounter, kind)


def save_history(
    *, clinic_id: UUID, encounter_id: UUID, change: HistoryChange
) -> HistoryAssessment:
    """Append one explicit declaration or entry version with atomic audit evidence."""
    encounter = authorize_history(clinic_id, encounter_id, write=True)
    kind, expected_revision, state = change.kind, change.expected_revision, change.state
    status, entry_id = change.status, change.entry_id
    model = _model(kind)
    reason, description = change.reason.strip(), change.description.strip()
    if (
        state not in HistoryAssessment.State.values
        or not reason
        or len(reason) > MAX_REASON
        or len(description) > MAX_DESCRIPTION
        or expected_revision < 0
        or (
            state == "documented"
            and (not description or status not in Problem.Status.values)
        )
        or (state != "documented" and (description or status or entry_id))
    ):
        message = (
            "Informe o estado explicitamente e preencha os campos do registro "
            "e o motivo."
        )
        raise ValidationError(message)
    actor = require_current_actor_clinic_roles(
        clinic_id, (UserClinicRole.Role.PHYSICIAN,)
    )
    with (
        decided(lambda: authorize_history(clinic_id, encounter_id, write=True)),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"ehr-history:{clinic_id}:{encounter.patient_id}:{kind}"],
        )
        context = _context(encounter, kind)
        if context.revision != expected_revision:
            message = "stale_revision"
            raise ClinicalConflictError(message)
        if state != "documented" and context.entries:
            message = "documented_entries"
            raise ClinicalConflictError(message)
        previous = next(
            (entry for entry in context.entries if entry.entry_id == entry_id), None
        )
        if entry_id is not None and previous is None:
            raise ClinicalAccessDeniedError
        if previous is not None:
            authorize_history(clinic_id, previous.assessment.encounter_id, write=True)
        assessment = HistoryAssessment.objects.create(
            organization_id=encounter.organization_id,
            clinic_id=clinic_id,
            patient_id=encounter.patient_id,
            encounter=encounter,
            kind=kind,
            state=state,
            revision=expected_revision + 1,
            author_id=actor,
            reason=reason,
        )
        # The binding trigger stamps provenance without exposing identity rows.
        assessment.refresh_from_db(fields=("author_label", "created_at"))
        if state == "documented":
            model.objects.create(
                organization_id=encounter.organization_id,
                assessment=assessment,
                entry_id=entry_id or uuid4(),
                version=previous.version + 1 if previous else 1,
                description=description,
                status=status,
            )
        record_phase1_event(
            "ehr.history.saved", clinic_id=clinic_id, affected_record_id=assessment.pk
        )
        return assessment
