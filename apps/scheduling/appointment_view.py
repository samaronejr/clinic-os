"""Manager-authorized appointment read for transition forms."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import DataError, transaction
from django.utils import timezone

from apps.audit.services import record_phase1_event
from apps.identity.current_context import (
    CurrentActorError,
    current_actor_id,
    practitioner_display_label,
)
from apps.scheduling.access import (
    AppointmentAccessDeniedError,
    authorized_appointment_manager_clinic,
)
from apps.scheduling.models import Appointment
from apps.scheduling.resource_booking import (
    authorized_transition_clinic,
    service_practitioners,
)
from apps.scheduling.timezones import format_local_minute

if TYPE_CHECKING:
    from apps.identity.models import Clinic


def _transition_view_clinic(appointment: Appointment) -> Clinic:
    if appointment.service_type_id is None:
        return authorized_appointment_manager_clinic(appointment.clinic_id)
    current_actor_id()
    return authorized_transition_clinic(appointment)


@dataclass(frozen=True, slots=True)
class AppointmentTransitionView:
    """Expose only transition-safe appointment display fields."""

    appointment_id: UUID
    clinic_id: UUID
    patient_display_name: str
    practitioner_id: UUID
    practitioner_display_identifier: str
    start_local: str
    end_local: str
    status: str
    cancellation_reason: str | None
    late: bool = False


def authorize_transition_view(*, appointment_id: UUID) -> None:
    """Decide the transition page's view scope, appending no view event.

    Transition writes re-render or redirect into this page. The tenant
    transaction commits any response below 500, so this scope is decided
    before the write: a refusal after it would keep the write.
    """
    if type(appointment_id) is not UUID:
        raise AppointmentAccessDeniedError
    try:
        appointment = Appointment.objects.get(pk=appointment_id)
        clinic = _transition_view_clinic(appointment)
    except (CurrentActorError, Appointment.DoesNotExist, DataError) as error:
        raise AppointmentAccessDeniedError from error
    if clinic.organization_id != appointment.organization_id:
        raise AppointmentAccessDeniedError


def view_appointment_for_transition(
    *,
    appointment_id: UUID,
) -> AppointmentTransitionView:
    """Return one opaque manager-visible appointment and append one view event."""
    if type(appointment_id) is not UUID:
        raise AppointmentAccessDeniedError
    with transaction.atomic():
        try:
            appointment = Appointment.objects.select_related("patient").get(
                pk=appointment_id
            )
            clinic = _transition_view_clinic(appointment)
            if clinic.organization_id != appointment.organization_id:
                raise AppointmentAccessDeniedError
            timezone_key = clinic.timezone
            if not isinstance(timezone_key, str):
                raise AppointmentAccessDeniedError
            # As in the agenda she comes from; the catalog of the three legacy
            # roles stays the second source, so nobody reads less than before.
            display_identifier = dict(service_practitioners(clinic.pk)).get(
                appointment.practitioner_id
            ) or practitioner_display_label(
                appointment.practitioner_id,
                appointment.clinic_id,
            )
        except (CurrentActorError, Appointment.DoesNotExist, DataError) as error:
            raise AppointmentAccessDeniedError from error
        result = AppointmentTransitionView(
            appointment_id=appointment.pk,
            clinic_id=appointment.clinic_id,
            patient_display_name=appointment.patient.full_name,
            practitioner_id=appointment.practitioner_id,
            practitioner_display_identifier=display_identifier,
            start_local=format_local_minute(appointment.start_at, timezone_key),
            end_local=format_local_minute(appointment.end_at, timezone_key),
            status=appointment.status,
            cancellation_reason=appointment.cancellation_reason,
            late=appointment.is_late(timezone.now()),
        )
        record_phase1_event(
            "scheduling.appointment.viewed",
            clinic_id=appointment.clinic_id,
            affected_record_id=appointment.pk,
        )
        return result
