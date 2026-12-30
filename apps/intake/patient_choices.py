"""Display identity for staff choices after authorization by the calling screen."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db.models import OuterRef, Subquery
from django.utils.formats import date_format
from django.utils.translation import gettext

from apps.intake.models import PatientClinicEnrollment, PatientDemographics

if TYPE_CHECKING:
    from uuid import UUID


def latest_social_name(patient_field: str = "patient_id") -> Subquery:
    """Select one encrypted value, never filter or sort by its plaintext."""
    return Subquery(
        PatientDemographics.objects.filter(patient_id=OuterRef(patient_field))
        .order_by("-version")
        .values("social_name")[:1]
    )


@dataclass(frozen=True, slots=True)
class EnrolledPatient:
    """Use the date to distinguish choices without adding it to the ledger."""

    enrollment_id: UUID
    patient_id: UUID
    name: str
    label: str


def enrolled_patients(*, clinic_id: UUID) -> list[EnrolledPatient]:
    """Keep billing patient IDs distinct from booking enrollment IDs."""
    rows = (
        PatientClinicEnrollment.objects.filter(clinic_id=clinic_id)
        .annotate(social=latest_social_name())
        .values_list(
            "pk",
            "patient_id",
            "patient__full_name",
            "social",
            "patient__birth_date",
        )
    )
    choices = []
    for key, patient_id, name, social, birth in rows:
        birthday = (
            date_format(birth, "SHORT_DATE_FORMAT")
            if birth
            else gettext("Not recorded")
        )
        display = social or name
        choices.append(
            EnrolledPatient(key, patient_id, display, f"{display} · {birthday}")
        )
    return sorted(choices, key=lambda row: (row.label.casefold(), row.enrollment_id))


def patient_choices(*, clinic_id: UUID) -> list[tuple[UUID, str]]:
    """Return booking choices keyed by enrollment, not patient."""
    return [
        (row.enrollment_id, row.label) for row in enrolled_patients(clinic_id=clinic_id)
    ]
