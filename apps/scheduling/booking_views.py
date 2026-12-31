"""Body-only legacy manager and RP-authorized service booking screen.

Both booking modes are POST. Neither the enrollment nor any demographic value
ever reaches a URL, so an unverified privileged challenge resumes at a blank,
authorized entry screen.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

from django import forms
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from apps.core.patient_context import (
    ContextSwitch,
    bind_patient_context,
    current_patient,
    switch_consequences,
)
from apps.core.person_labels import person_label
from apps.identity.otp import privileged_totp_required
from apps.intake.alias_access import PatientAliasedError
from apps.scheduling.access import authorized_agenda_scope, authorized_view_scope
from apps.scheduling.agenda_presenter import (
    DAY_VIEW,
    agenda_screen,
    agenda_url,
)
from apps.scheduling.appointment_creation import (
    ServiceBooking,
    create_service_appointment,
)
from apps.scheduling.appointment_forms import (
    BOOKED_MESSAGE,
    BOOKING_PRACTITIONER_MESSAGE,
    CONFLICTING_BOOKING_KEY_MESSAGE,
    INVALID_BOOKING_MESSAGE,
    SLOT_MESSAGE,
    WINDOW_MESSAGE,
    AppointmentCreateForm,
    AppointmentPrepareForm,
)
from apps.scheduling.availability_presenter import (
    manager_choices,
    practitioner_choices,
)
from apps.scheduling.booking_entry import _configure_resources
from apps.scheduling.booking_queries import MissingRoomError
from apps.scheduling.receipts import remember
from apps.scheduling.resource_booking import (
    authorized_service_clinic,
    service_practitioners,
)
from apps.scheduling.resource_definitions import configuration_clinic
from apps.scheduling.resource_errors import SchedulingRuleError
from apps.scheduling.services import (
    AppointmentAccessDeniedError,
    AppointmentAvailabilityError,
    AppointmentCreateInputError,
    AppointmentIdempotencyConflictError,
    AppointmentPractitionerError,
    AvailabilityAccessDeniedError,
    SlotConflict,
    create_appointment,
    prepare_booking,
)

if TYPE_CHECKING:
    from django.http import HttpRequest

    from apps.core.patient_context import SwitchConsequence
    from apps.scheduling.models import Appointment
    from apps.scheduling.services import BookingPreparation

SEE_OTHER: Final = 303
NO_CONTENT: Final = 204
BOOK_TEMPLATE: Final = "scheduling/appointment_book.html"
BOOK_PARTIAL: Final = "scheduling/partials/booking_panel.html"
PREPARE_MODE: Final = "prepare"
CREATE_MODE: Final = "create"


def appointment_create_continuation(clinic_id: UUID) -> str:
    """Keep legacy returns while giving RP staff their scoped booking entry."""
    try:
        with transaction.atomic():
            try:
                authorized_view_scope(clinic_id)
            except AvailabilityAccessDeniedError as error:
                if error.__cause__ is not None:
                    raise
                configuration_clinic(clinic_id)
                return reverse("scheduling:resource-settings", args=(clinic_id,))
    except (AppointmentAccessDeniedError, AvailabilityAccessDeniedError):
        # A safe continuation never grants authority. The savepoint also
        # leaves malformed GUC refusal to the view without an aborted txn.
        pass
    return reverse("intake:patient-list", args=(clinic_id,))


def _is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def _choices(preparation: BookingPreparation) -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(entry.practitioner_id), person_label(entry.display_identifier))
        for entry in preparation.practitioners
    )


def _booking_context(
    clinic_id: UUID,
    preparation: BookingPreparation,
    form: AppointmentCreateForm,
) -> dict[str, object]:
    list_url = appointment_create_continuation(clinic_id)
    return {
        "book_url": reverse("scheduling:appointment-create", args=(clinic_id,)),
        "clinic_id": clinic_id,
        "form": form,
        "list_url": list_url,
        "list_is_settings": list_url
        == reverse("scheduling:resource-settings", args=(clinic_id,)),
        "patient_display_name": preparation.patient_display_name,
        "practitioners": preparation.practitioners,
        "timezone_key": agenda_screen(clinic_id).timezone_key,
        "window_count": sum(len(entry.windows) for entry in preparation.practitioners),
    }


def _render_booking(
    request: HttpRequest,
    context: dict[str, object],
) -> HttpResponseBase:
    template = BOOK_PARTIAL if _is_htmx(request) else BOOK_TEMPLATE
    return render(request, template, context)


def _authorize_service_practitioner(request: HttpRequest, clinic_id: UUID) -> None:
    try:
        practitioner_id = forms.UUIDField(required=False).clean(
            request.POST.get("practitioner")
        )
    except forms.ValidationError as error:
        raise Http404 from error
    authorized_service_clinic(clinic_id, practitioner_id)


def _preparation(request: HttpRequest, clinic_id: UUID) -> BookingPreparation:
    form = AppointmentPrepareForm(data=request.POST)
    if not form.is_valid():
        raise Http404
    service_id = form.cleaned_data["service_type_id"]
    resource_ids: tuple[UUID, ...] = ()
    if service_id is not None:
        _authorize_service_practitioner(request, clinic_id)
        try:
            resource_ids = tuple(
                UUID(pk) for pk in request.POST.getlist("resource_ids")
            )
        except ValueError as error:
            raise Http404 from error
    return prepare_booking(
        clinic_id=clinic_id,
        enrollment_id=form.selected_enrollment(),
        service_type_id=service_id,
        resource_ids=resource_ids,
    )


def _prepared(request: HttpRequest, clinic_id: UUID) -> HttpResponseBase:
    consequences: tuple[SwitchConsequence, ...] = ()
    with transaction.atomic():
        preparation = _preparation(request, clinic_id)
        previous = current_patient(request, clinic_id)
        if previous != preparation.enrollment_id:
            consequences = switch_consequences(
                ContextSwitch(clinic_id, previous, preparation.enrollment_id)
            )
        if consequences:
            # Nobody sees this page, so its viewed event must not remain.
            transaction.set_rollback(True)
    if consequences:
        return HttpResponse(
            consequences[0].message, status=409, content_type="text/plain"
        )
    bind_patient_context(
        request, clinic_id=clinic_id, enrollment_id=preparation.enrollment_id
    )
    blank = AppointmentCreateForm(_choices(preparation))
    _configure_resources(blank, clinic_id)
    blank.initial["enrollment_id"] = str(preparation.enrollment_id)
    if preparation.service_type_id is not None:
        blank.initial["service_type_id"] = str(preparation.service_type_id)
        blank.initial["resource_ids"] = [str(pk) for pk in preparation.resource_ids]
    blank.initial["idempotency_key"] = str(uuid4())
    return _render_booking(request, _booking_context(clinic_id, preparation, blank))


def _booked(form: AppointmentCreateForm, clinic_id: UUID) -> Appointment | None:
    service_id = form.cleaned_data["service_type_id"]
    if service_id is None and form.cleaned_data["resource_ids"]:
        form.add_error(None, INVALID_BOOKING_MESSAGE)
        return None
    try:
        if service_id is not None:
            appointment = create_service_appointment(
                clinic_id=clinic_id,
                enrollment_id=form.selected_enrollment(),
                practitioner_id=form.selected_practitioner(),
                booking=ServiceBooking(
                    form.local_range(),
                    service_id,
                    tuple(UUID(pk) for pk in form.cleaned_data["resource_ids"]),
                ),
                idempotency_key=form.cleaned_data["idempotency_key"],
            )
        else:
            appointment = create_appointment(
                clinic_id=clinic_id,
                enrollment_id=form.selected_enrollment(),
                practitioner_id=form.selected_practitioner(),
                local_range=form.local_range(),
                idempotency_key=form.cleaned_data["idempotency_key"],
            )
    except SchedulingRuleError as error:
        form.rule_code = error.code
        form.add_error("resource_ids" if error.needs_room else None, str(error.message))
    except AppointmentIdempotencyConflictError:
        form.add_error(None, CONFLICTING_BOOKING_KEY_MESSAGE)
    except SlotConflict:
        form.add_error(None, SLOT_MESSAGE)
    except AppointmentAvailabilityError:
        form.add_error(None, WINDOW_MESSAGE)
    except AppointmentPractitionerError:
        form.add_error(None, BOOKING_PRACTITIONER_MESSAGE)
    except AppointmentCreateInputError:
        form.add_error(None, INVALID_BOOKING_MESSAGE)
    else:
        return appointment
    return None


def _booked_response(
    request: HttpRequest,
    appointment: Appointment,
    local_date: str,
) -> HttpResponseBase:
    target = agenda_url(appointment.clinic_id, DAY_VIEW, local_date, 1)
    remember(request, target, appointment, hint=str(BOOKED_MESSAGE))
    if _is_htmx(request):
        response: HttpResponseBase = HttpResponse(status=NO_CONTENT)
        response.headers["HX-Redirect"] = target
        return response
    accepted = redirect(target, permanent=False)
    accepted.status_code = SEE_OTHER
    return accepted


def _created(request: HttpRequest, clinic_id: UUID) -> HttpResponseBase:
    if request.POST.get("service_type_id"):
        _authorize_service_practitioner(request, clinic_id)
        choices = tuple(
            (str(pk), person_label(label))
            for pk, label in service_practitioners(clinic_id)
        )
    else:
        choices = practitioner_choices(manager_choices(clinic_id))
    form = AppointmentCreateForm(choices, request.POST)
    _configure_resources(form, clinic_id)
    appointment = _booked(form, clinic_id) if form.is_valid() else None
    if appointment:
        return _booked_response(
            request, appointment, form.local_range().start_local[:10]
        )
    with transaction.atomic():
        try:
            preparation = _preparation(request, clinic_id)
        except MissingRoomError as error:
            preparation = error.preparation
            if not form.has_error("resource_ids"):
                form.add_error("resource_ids", _("Choose a room for this service."))
            form.rule_code = error.code
        if form.rule_code:
            transaction.set_rollback(True)
    if current_patient(request, clinic_id) == preparation.enrollment_id:
        # A refused booking keeps its own patient in view, without a new read event.
        bind_patient_context(
            request,
            clinic_id=clinic_id,
            enrollment_id=preparation.enrollment_id,
            record_view=False,
        )
    return _render_booking(request, _booking_context(clinic_id, preparation, form))


@privileged_totp_required(appointment_create_continuation)
@require_http_methods(["POST"])
def appointment_create_view(
    request: HttpRequest,
    clinic_id: UUID,
) -> HttpResponseBase:
    """Prepare one booking window set or create one explicit appointment."""
    mode = request.POST.get("mode", "")
    if mode not in {PREPARE_MODE, CREATE_MODE}:
        raise Http404
    try:
        # The RP service screen and its agenda destination share booking scope.
        # Legacy booking keeps its narrower role guard. Decide both scopes
        # before preparation can append a viewed event or creation can write.
        if request.POST.get("service_type_id"):
            _authorize_service_practitioner(request, clinic_id)
            authorized_agenda_scope(clinic_id)
        else:
            authorized_view_scope(clinic_id)
        if mode == PREPARE_MODE:
            return _prepared(request, clinic_id)
        return _created(request, clinic_id)
    except (AppointmentAccessDeniedError, AvailabilityAccessDeniedError) as error:
        raise Http404 from error
    except PatientAliasedError:
        return HttpResponse(
            _("Choose the surviving registration to create a new appointment."),
            status=409,
        )
    except SchedulingRuleError as error:
        return HttpResponse(str(error.message), status=409)
