"""Native, body-only pt-BR patient scheduling screens."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.db import connection
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.intake.portal_forms import bind_portal_form
from apps.scheduling import patient_review
from apps.scheduling.models import Appointment
from apps.scheduling.patient_authority import PatientBookingScope
from apps.scheduling.patient_booking import (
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


type Outcome = tuple[str, UUID | None] | Appointment | dict[str, object] | None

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


FIELDS = frozenset(
    {
        "csrfmiddlewaretoken",
        "form_owner",
        "action",
        "day",
        "slot",
        "idempotency_key",
        "appointment_id",
        "service_type_id",
        "confirmation",
    }
)


def _submit(request: HttpRequest, key: str) -> Outcome:
    """Reject scope fields; run one closed operation, or pick what to show.

    ``slots`` takes the service choice from the body (never the URL); a
    malformed service selector is the same denial as an unknown one.
    """
    if set(request.POST) - FIELDS:
        raise AppointmentAccessDeniedError
    action = request.POST.get("action", "")
    if action == "slots":
        raw = request.POST.get("service_type_id", "")
        try:
            return "slots", UUID(raw) if raw else None
        except ValueError as error:
            raise AppointmentAccessDeniedError from error
    if action == "choose":
        return "choose", UUID(request.POST.get("appointment_id", ""))
    if action not in {"book", "cancel", "reschedule"}:
        raise AppointmentCreateInputError
    if action == "book":
        return patient_review.book(request, key)
    appointment_id = UUID(request.POST.get("appointment_id", ""))
    if action == "cancel":
        return cancel_patient_appointment(appointment_id)
    return reschedule_patient_appointment(appointment_id, request.POST["slot"])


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
    request: HttpRequest, scope: PatientBookingScope, day: date
) -> tuple[Outcome, str]:
    try:
        if request.POST.get("action") in {"book", "cancel", "reschedule"} and not (
            set(request.POST) - FIELDS
        ):
            if "confirmation" not in request.POST:
                return patient_review.review(request, scope, day), ""
            patient_review.check_review(request, scope)
        return _submit(request, request.POST.get("idempotency_key", "")), ""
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
    # This is always a patient request: use the booking resolver directly
    # instead of probing for a staff call before the extra family projection.
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM clinic_app.patient_booking_scope()")
        row = cursor.fetchone()
    if row is None:
        raise AppointmentAccessDeniedError
    scope = PatientBookingScope(*row)
    if refusal_page := bind_portal_form(request, screen="booking"):
        return refusal_page
    zone = ZoneInfo(scope.timezone)
    today = timezone.now().astimezone(zone).date()
    error = refusal = ""
    outcome: tuple[str, UUID | None] | None = None
    key = str(uuid4())
    raw_day = (
        request.POST.get("day") if request.method == "POST" else request.GET.get("day")
    )
    try:
        day = date.fromisoformat(raw_day) if raw_day else today
    except ValueError:
        day = today
        error = "Confira a data e tente novamente."
    if request.method == "POST":
        submitted, refusal = _submission_result(request, scope, day)
        if isinstance(submitted, Appointment):
            return patient_review.recorded(request, scope, submitted)
        if isinstance(submitted, dict):
            return render(
                request,
                "scheduling/patient_booking.html",
                {"scope": scope, "day": day.isoformat(), **submitted},
            )
        outcome = submitted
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
            **patient_review.result(request, scope, appointments),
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
