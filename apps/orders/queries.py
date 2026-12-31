"""Authorization precedes chart selection, trend values and aggregate counts."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING
from uuid import uuid4

from django.db import connection
from django.db.models import (
    BooleanField,
    Exists,
    OuterRef,
    Prefetch,
    prefetch_related_objects,
)
from django.db.models.expressions import RawSQL

from apps.identity.current_context import CurrentActorError, require_permission
from apps.orders.access import require_ingest
from apps.orders.models import (
    ResultAcknowledgment,
    ResultMatch,
    ResultObservation,
    ResultRelease,
)
from apps.orders.storage import result_storage
from apps.orders.values import OrdersAccessDeniedError

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from django.db.models import QuerySet


@dataclass(frozen=True, slots=True)
class WorkspaceResult:
    """Current version metadata and patient-facing receipt state only."""

    number: int
    critical: bool
    created_at: datetime
    acknowledged: bool
    patient_released: bool


@dataclass(frozen=True)
class ResultRow:
    """One current filed source; historical receipts cannot label it reviewed."""

    match: ResultMatch
    acknowledged: bool
    released: bool
    correction_key: UUID = field(default_factory=uuid4)
    can_acknowledge: bool = False
    can_release: bool = False
    can_upload: bool = False
    patient_released: bool = False

    @cached_property
    def report_available(self) -> bool:
        """Presence only; downloading independently verifies the source."""
        return result_storage().available(self.match.version.storage_key)

    @property
    def reviewable(self) -> bool:
        """Do not offer a review with nothing to read."""
        return self.report_available or any(
            item.source["value"].strip()
            for item in self.match.version.observations.all()
        )


@dataclass(frozen=True, slots=True)
class TrendRow:
    """A table is the exact-source alternative to guessing numeric conversions."""

    recorded_at: datetime
    code: str
    value: str
    unit: str
    reference_interval: str
    abnormal_flag: str


def _current_matches(*, clinic_id: UUID, enrollment_id: UUID) -> QuerySet[ResultMatch]:
    """No unauthorized caller learns whether the patient has results."""
    try:
        require_permission(
            "result.read", clinic_id=clinic_id, patient_enrollment_id=enrollment_id
        )
    except CurrentActorError as error:
        raise OrdersAccessDeniedError from error
    return (
        ResultMatch.objects.filter(
            clinic_id=clinic_id, order__enrollment_id=enrollment_id
        )
        .annotate(
            current=RawSQL(
                "clinic_app.orders_is_current(orders_resultmatch.version_id)",
                (),
                output_field=BooleanField(),
            )
        )
        .filter(current=True)
        .order_by("-version__created_at")[:200]
    )


def workspace_results(
    *, clinic_id: UUID, enrollment_id: UUID
) -> tuple[WorkspaceResult, ...]:
    """Read the workspace without loading encrypted identities or action grants."""
    matches = _current_matches(clinic_id=clinic_id, enrollment_id=enrollment_id)
    rows = matches.values_list(
        "version__number",
        "version__critical",
        "version__created_at",
        Exists(ResultAcknowledgment.objects.filter(version_id=OuterRef("version_id"))),
        Exists(
            ResultRelease.objects.filter(
                version_id=OuterRef("version_id"), audience="patient"
            )
        ),
    )
    return tuple(WorkspaceResult(*row) for row in rows)


def result_rows(*, clinic_id: UUID, enrollment_id: UUID) -> tuple[ResultRow, ...]:
    """Include action authority and release state for the Results page."""
    releases = ResultRelease.objects.filter(version_id=OuterRef("version_id"))
    matched = (
        _current_matches(clinic_id=clinic_id, enrollment_id=enrollment_id)
        .select_related("version", "order__enrollment__patient")
        .annotate(
            acknowledged=Exists(
                ResultAcknowledgment.objects.filter(version_id=OuterRef("version_id"))
            ),
            released=Exists(releases),
            patient_released=Exists(releases.filter(audience="patient")),
        )
    )
    rows = []
    for row in matched:
        allowed: set[str] = set()
        for permission in ("result.acknowledge", "result.release"):
            try:
                require_permission(
                    permission,
                    clinic_id=clinic_id,
                    patient_enrollment_id=enrollment_id,
                )
            except CurrentActorError:
                continue
            allowed.add(permission)
        can_upload = False
        try:
            require_ingest(clinic_id=clinic_id, order_id=row.order_id)
        except OrdersAccessDeniedError:
            pass
        else:
            can_upload = True
        rows.append(
            ResultRow(
                row,
                row.acknowledged,
                row.released,
                can_acknowledge="result.acknowledge" in allowed,
                can_release="result.release" in allowed,
                can_upload=can_upload,
                patient_released=row.patient_released,
            )
        )
    return tuple(rows)


def trends(*, clinic_id: UUID, enrollment_id: UUID) -> tuple[TrendRow, ...]:
    """Keep source decimal separators, units and flags; never infer normal ranges."""
    return review_series(clinic_id=clinic_id, enrollment_id=enrollment_id)[1]


def review_series(
    *, clinic_id: UUID, enrollment_id: UUID
) -> tuple[tuple[ResultRow, ...], tuple[TrendRow, ...]]:
    """Share one ordered observation read between the cards and their trend table."""
    rows = result_rows(clinic_id=clinic_id, enrollment_id=enrollment_id)
    prefetch_related_objects(
        [row.match.version for row in rows],
        Prefetch(
            "observations", queryset=ResultObservation.objects.order_by("position")
        ),
    )
    observations = tuple(
        TrendRow(
            row.match.version.created_at,
            observation.source["code"],
            observation.source["value"],
            observation.source["unit"],
            observation.source["reference_interval"],
            observation.source["abnormal_flag"],
        )
        for row in reversed(rows)
        for observation in row.match.version.observations.all()
    )
    return rows, observations


@dataclass(frozen=True, slots=True)
class PatientSource:
    """Only an audience-authorized source descriptor can leave the resolver."""

    version_id: UUID
    number: int
    created_at: datetime
    storage_key: str
    sha256: str
    size_bytes: int
    content_type: str


def patient_sources(*, version_id: UUID | None = None) -> tuple[PatientSource, ...]:
    """One resolver rechecks session, delegate, release, version and acknowledgment."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM clinic_app.orders_patient_sources(%s)", [version_id]
        )
        sources = tuple(PatientSource(*row) for row in cursor.fetchall())
        if sources:
            # A delegate read appears in the represented patient's access log.
            cursor.execute("SELECT clinic_app.record_delegate_access('result')")
        return sources
