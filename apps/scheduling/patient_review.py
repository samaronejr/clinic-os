"""Native review shared by the portal and the verified public page."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core import signing
from django.shortcuts import redirect
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext

from apps.scheduling.appointment_errors import (
    AppointmentAvailabilityError,
    AppointmentCreateInputError,
    AppointmentTerminalError,
)
from apps.scheduling.appointment_locking import acquire_appointment_write_gates
from apps.scheduling.appointment_transition_state import transition_write_target
from apps.scheduling.models import Appointment
from apps.scheduling.patient_booking import (
    SLOT_SALT,
    book_patient_slot,
    patient_appointment,
    patient_appointments,
    patient_services,
    patient_slot_choice,
    patient_slots,
)

if TYPE_CHECKING:
    from datetime import date

    from django.http import HttpRequest, HttpResponse

    from apps.scheduling.patient_authority import PatientBookingScope
    from apps.scheduling.patient_booking import PatientSlot


def _choice(
    request: HttpRequest,
    scope: PatientBookingScope,
    day: date,
    visit: Appointment | None,
) -> PatientSlot | Appointment:
    token = request.POST.get("slot", "")
    try:
        choice = signing.loads(token, salt=SLOT_SALT, max_age=8 * 60 * 60)
    except signing.BadSignature as error:
        raise AppointmentCreateInputError from error
    service = UUID(choice["service"]) if "service" in choice else None
    if service and not any(s.service_type_id == service for s in patient_services()):
        raise AppointmentCreateInputError
    slots = patient_slots(day, visit.pk if visit else None, service_type_id=service)
    for slot in slots:
        if signing.loads(slot.token, salt=SLOT_SALT) == choice:
            return slot
    # Back can resend the question after booking. A used key belongs to this
    # patient's own list, not to a stranger who took the time.
    if visit is None:
        for row in patient_appointments():
            if str(row.idempotency_key) != request.POST.get("idempotency_key"):
                continue
            if (
                choice["session"] == str(scope.session_id)
                and choice["practitioner"] == str(row.practitioner_id)
                and service == row.service_type_id
                and _already_done(request, scope, row)
            ):
                return row
            raise AppointmentTerminalError
    raise AppointmentAvailabilityError


def _decision(request: HttpRequest, scope: PatientBookingScope) -> list[str]:
    body = request.POST
    return [
        request.path,
        str(scope.session_id),
        body["form_owner"],
        body["action"],
        body.get("appointment_id", ""),
        body.get("slot", ""),
        body.get("idempotency_key", ""),
        body.get("day", ""),
        body.get("service_type_id", ""),
    ]


def review(
    request: HttpRequest, scope: PatientBookingScope, day: date
) -> dict[str, object] | Appointment:
    """Read the preview without holding a slot or changing a visit."""
    action = request.POST["action"]
    visit = None
    if action != "book":
        pk = UUID(request.POST.get("appointment_id", ""))
        visit = patient_appointment(pk, for_review=True)
        if visit.status != Appointment.Status.SCHEDULED:
            raise AppointmentTerminalError
    slot = None
    if action != "cancel":
        slot = _choice(request, scope, day, visit)
        if isinstance(slot, Appointment):
            return slot
    service = visit.service_type if visit else None
    kind = service.name if service else gettext("General appointment")
    if slot and slot.service_type_id:
        kind = next(
            item.name
            for item in patient_services()
            if item.service_type_id == slot.service_type_id
        )
    return {
        "review": action,
        "original": visit,
        "selected": slot,
        "professional": slot.practitioner if slot else None,
        "kind": kind,
        "confirmation": signing.dumps(
            [_decision(request, scope), visit.revision if visit else None],
            salt="patient.review",
            compress=True,
        ),
    }


def check_review(request: HttpRequest, scope: PatientBookingScope) -> None:
    """Accept only the reviewed revision or its exact one-step result."""
    try:
        decision, revision = signing.loads(
            request.POST["confirmation"], salt="patient.review", max_age=8 * 60 * 60
        )
    except signing.BadSignature as error:
        raise AppointmentCreateInputError from error
    if decision != _decision(request, scope):
        raise AppointmentCreateInputError
    if revision is not None:
        visit = patient_appointment(UUID(request.POST["appointment_id"]))
        acquire_appointment_write_gates(target=transition_write_target(visit))
        visit = patient_appointment(visit.pk)
        if visit.revision != revision and not (
            visit.revision == revision + 1 and _already_done(request, scope, visit)
        ):
            raise AppointmentTerminalError


def _already_done(
    request: HttpRequest, scope: PatientBookingScope, visit: Appointment
) -> bool:
    """Match the stored outcome before replaying an interrupted confirmation."""
    if request.POST["action"] == "cancel":
        return (
            visit.status == Appointment.Status.CANCELLED
            and visit.cancellation_reason
            == Appointment.CancellationReason.PATIENT_REQUEST
        )
    choice = patient_slot_choice(request.POST["slot"])
    zone = ZoneInfo(scope.timezone)
    return (
        choice is not None
        and visit.status == Appointment.Status.SCHEDULED
        and choice.start_local
        == visit.start_at.astimezone(zone).strftime("%Y-%m-%dT%H:%M")
        and choice.end_local == visit.end_at.astimezone(zone).strftime("%Y-%m-%dT%H:%M")
    )


def book(request: HttpRequest, key: str) -> Appointment:
    """Never report a closed appointment returned by a previously used key as booked."""
    visit = book_patient_slot(token=request.POST["slot"], idempotency_key=UUID(key))
    if visit.status not in {Appointment.Status.SCHEDULED, Appointment.Status.REQUESTED}:
        raise AppointmentTerminalError
    return visit


def _receipt(scope: PatientBookingScope, visit: Appointment) -> str:
    # No selectors or visit details in URLs, messages or cookies.
    return salted_hmac(
        "patient.result",
        f"{scope.session_id}:{visit.pk}:{visit.start_at.timestamp()}:{visit.status}",
        algorithm="sha256",
    ).hexdigest()


def recorded(
    request: HttpRequest, scope: PatientBookingScope, visit: Appointment
) -> HttpResponse:
    """Redirect after a write. The next page reads details under patient RLS."""
    messages.success(request, request.POST["action"], extra_tags=_receipt(scope, visit))
    response = redirect(request.path)
    response.status_code = 303
    return response


def result(
    request: HttpRequest,
    scope: PatientBookingScope,
    visits: tuple[Appointment, ...] | None = None,
) -> dict[str, object]:
    """Consume a matching result only once, including after a double submit."""
    receipts = {m.extra_tags: str(m) for m in messages.get_messages(request)}
    if receipts:
        if visits is None:
            visits = patient_appointments()
        for visit in visits:
            action = receipts.get(_receipt(scope, visit))
            if action:
                return {"result": action, "changed": visit}
    return {}
