"""Native, body-only pt-BR patient scheduling screens."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.scheduling.models import Appointment
from apps.scheduling.patient_authority import require_patient_booking_scope
from apps.scheduling.patient_booking import (
    book_patient_slot,
    cancel_patient_appointment,
    patient_appointments,
    patient_services,
    patient_slot_choice,
    patient_slots,
    reschedule_patient_appointment,
)
from apps.scheduling.resource_errors import SchedulingRuleError
from apps.scheduling.services import (
    AppointmentAccessDeniedError,
    AppointmentAvailabilityError,
    AppointmentCancellationConflictError,
    AppointmentCreateInputError,
    AppointmentIdempotencyConflictError,
    AppointmentPractitionerError,
    AppointmentRescheduleInputError,
    AppointmentTerminalError,
    SlotConflict,
)

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

CLOSED: Final = frozenset(
    {
        Appointment.Status.CANCELLED,
        Appointment.Status.COMPLETED,
        Appointment.Status.EXPIRED,
        Appointment.Status.NO_SHOW,
    }
)


@require_http_methods(["GET", "POST"])
def patient_booking_view(request: HttpRequest) -> HttpResponse:
    """Choose, book, inspect and transition only the invited clinic enrollment."""
    try:
        return _screen(request)
    except AppointmentAccessDeniedError:
        return render(
            request, "intake/patient_gate.html", {"state": "required"}, status=403
        )


def _submit(request: HttpRequest, key: str) -> tuple[str, UUID | None] | None:
    """Reject scope fields; run one closed operation, or pick what to show.

    ``slots`` takes the service choice from the body (never the URL); a
    malformed service selector is the same denial as an unknown one.
    """
    if set(request.POST) - {
        "csrfmiddlewaretoken",
        "action",
        "day",
        "slot",
        "idempotency_key",
        "appointment_id",
        "service_type_id",
    }:
        raise AppointmentAccessDeniedError
    action = request.POST.get("action", "")
    if action == "slots":
        raw = request.POST.get("service_type_id", "")
        try:
            return "slots", UUID(raw) if raw else None
        except ValueError as error:
            raise AppointmentAccessDeniedError from error
    if action == "book":
        book_patient_slot(token=request.POST.get("slot", ""), idempotency_key=UUID(key))
        return None
    if action not in {"cancel", "choose", "reschedule"}:
        raise AppointmentCreateInputError
    appointment_id = UUID(request.POST.get("appointment_id", ""))
    if action == "choose":
        return "choose", appointment_id
    if action == "cancel":
        cancel_patient_appointment(appointment_id)
    else:
        reschedule_patient_appointment(appointment_id, request.POST.get("slot", ""))
    return None


def _refused_choice(request: HttpRequest) -> tuple[str, UUID | None] | None:
    """Keep the visit being moved, or the service, when a time is refused.

    A refused move that came back as a plain booking would book a second visit.
    """
    action = request.POST.get("action")
    if action == "reschedule":
        try:
            return "choose", UUID(request.POST.get("appointment_id", ""))
        except ValueError:
            return None
    if action == "book":
        choice = patient_slot_choice(request.POST.get("slot", ""))
        return "slots", choice.service_type_id if choice else None
    return None


def _submission_result(
    request: HttpRequest, key: str
) -> tuple[tuple[str, UUID | None] | None, str]:
    try:
        return _submit(request, key), ""
    except (ValueError, AppointmentCreateInputError, AppointmentRescheduleInputError):
        return (
            _refused_choice(request),
            "Confira o horário selecionado e tente novamente.",
        )
    except SchedulingRuleError as error:
        return _refused_choice(request), str(error.message)
    except (AppointmentAvailabilityError, AppointmentPractitionerError, SlotConflict):
        return (
            _refused_choice(request),
            "Este horário não está mais disponível. Escolha outro horário.",
        )
    except (
        AppointmentIdempotencyConflictError,
        AppointmentCancellationConflictError,
        AppointmentTerminalError,
    ):
        return (
            None,
            "A consulta mudou. Confira suas consultas antes de tentar novamente.",
        )


def _screen(request: HttpRequest) -> HttpResponse:
    scope = require_patient_booking_scope()
    zone = ZoneInfo(scope.timezone)
    today = timezone.now().astimezone(zone).date()
    error = refusal = ""
    outcome: tuple[str, UUID | None] | None = None
    key = request.POST.get("idempotency_key", str(uuid4()))
    raw_day = (
        request.POST.get("day") if request.method == "POST" else request.GET.get("day")
    )
    try:
        day = date.fromisoformat(raw_day) if raw_day else today
    except ValueError:
        day = today
        error = "Confira a data e tente novamente."
    if request.method == "POST":
        outcome, refusal = _submission_result(request, key)
        if not refusal and outcome is None:
            response = redirect("scheduling:patient-booking")
            response.status_code = 303
            return response
    appointment_id = outcome[1] if outcome and outcome[0] == "choose" else None
    service_id = outcome[1] if outcome and outcome[0] == "slots" else None
    services = patient_services()
    service = next((row for row in services if row.service_type_id == service_id), None)
    if refusal and service is None:
        # The service itself may be what was withdrawn since it was offered.
        service_id = None
    appointments = patient_appointments()
    # By its end: a visit that runs over midnight is still to come or under way.
    midnight = datetime.combine(today, time.min, zone)
    current = [row for row in appointments if row.end_at > midnight]
    return render(
        request,
        "scheduling/patient_booking.html",
        {
            "scope": scope,
            "day": day.isoformat(),
            "error": refusal or error,
            "refused": patient_slot_choice(request.POST.get("slot", ""))
            if refusal and outcome
            else None,
            "services": services,
            "service": service,
            "slots": patient_slots(day, appointment_id, service_type_id=service_id),
            "current": sorted(current, key=lambda row: row.status in CLOSED),
            "past": [row for row in reversed(appointments) if row not in current],
            "moving": next(
                (
                    row
                    for row in appointments
                    if row.pk == appointment_id
                    and row.status == Appointment.Status.SCHEDULED
                ),
                None,
            ),
            "choosing": outcome is not None
            or (request.method == "GET" and bool(raw_day)),
            "appointment_id": appointment_id,
            "idempotency_key": key,
        },
        status=409 if refusal or error else 200,
    )
