"""Translate stored clinical vocabulary without placing authority in the UI."""

from collections.abc import Iterable
from typing import Protocol
from uuid import UUID

from django import template
from django.utils.translation import gettext_lazy as _

from apps.core.patient_context import patient_context_allowed
from apps.ehr.inbox import _assigned
from apps.ehr.longitudinal_access import patient_scope
from apps.ehr.longitudinal_values import CODES, unit_symbol
from apps.ehr.models import ClinicalDocumentVersion
from apps.ehr.services import ClinicalAccessDeniedError
from apps.ehr.workspace_forms import ROUTE_CHOICES

register = template.Library()


class Visit(Protocol):
    """Shared fields on the day, agenda and grid read models."""

    @property
    def appointment_id(self) -> UUID:
        """The scheduled appointment, not a clinical identifier."""
        ...

    @property
    def status(self) -> str:
        """The stored appointment state."""
        ...


@register.simple_tag
def finished_encounters(clinic_id: UUID, visits: Iterable[Visit]) -> dict[UUID, UUID]:
    """Resolve only assigned, visible records, without reading any note text."""
    completed = [row.appointment_id for row in visits if row.status == "completed"]
    if not completed or not patient_context_allowed(clinic_id=clinic_id):
        return {}
    visible = dict(
        ClinicalDocumentVersion.objects.filter(
            document__encounter__clinic_id=clinic_id,
            document__encounter__appointment_id__in=completed,
            document__encounter__appointment__status="completed",
            state__in=("draft", "finalized"),
        ).values_list("document__encounter__appointment_id", "document__encounter_id")
    )
    assigned = _assigned(set(visible.values()))
    return {pk: record for pk, record in visible.items() if record in assigned}


@register.filter
def visit_record(records: dict[UUID, UUID], appointment_id: UUID) -> UUID | None:
    """Look up one POST selector in the page's assigned encounters."""
    return records.get(appointment_id)


@register.filter
def provenance_style(value: str) -> str:
    """Adapt domain vocabulary to the shared provenance badge."""
    return {
        "reported_by_patient": "reported",
        "clinician_confirmed": "confirmed",
        "observed": "observed",
        "imported": "imported",
        "ai_drafted": "ai_drafted",
    }.get(value, "reported")


@register.filter
def record_kind(value: str) -> str:
    """Render kinds as pt-BR labels, never database enums."""
    return str(
        {
            "observation": _("Observation"),
            "medication": _("Medication"),
            "note": _("Clinical note"),
            "encounter": _("Encounter"),
            "addendum": _("Addendum"),
        }.get(value, _("Clinical record"))
    )


@register.filter
def observation_label(value: str) -> str:
    """Look up the label from the installed immutable local vocabulary."""
    code = CODES.get(value)
    return str(code.label) if code is not None else str(_("Observation"))


@register.filter
def observation_unit(value: str) -> str:
    """Print the symbol of a stored UCUM unit (37,5 °C, never 37,5 Cel)."""
    return unit_symbol(value)


@register.filter
def route_label(value: str) -> str:
    """Translate the closed medication route vocabulary."""
    return str(dict(ROUTE_CHOICES).get(value, _("Other")))


@register.filter
def clinical_decimal(value: str) -> str:
    """Display retained decimal strings with a comma, without float conversion."""
    return {
        "yes": str(_("Yes")),
        "no": str(_("No")),
        "unknown": str(_("Unknown")),
    }.get(value, value.replace(".", ","))


@register.simple_tag
def patient_workspace_allowed(clinic_id: UUID, enrollment_id: UUID) -> bool:
    """Hide the clinical entry when current scope would refuse it."""
    try:
        patient_scope(clinic_id=clinic_id, enrollment_id=enrollment_id, action="read")
    except ClinicalAccessDeniedError:
        return False
    return True
