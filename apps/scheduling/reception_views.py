"""Native reception forms and a separately authenticated, read-only public display."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from django import forms
from django.conf import settings
from django.db import connection, transaction
from django.http import Http404, HttpResponseBase
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.identity.current_context import CurrentActorError, require_permission
from apps.identity.otp import privileged_totp_required
from apps.scheduling.access import AppointmentAccessDeniedError
from apps.scheduling.appointment_lifecycle import (
    AppointmentLifecycleError,
    AppointmentLifecycleInputError,
    mark_no_show,
)
from apps.scheduling.models import Appointment, QueueEntry, Resource
from apps.scheduling.receipts import named
from apps.scheduling.reception import (
    OTHER_DAY_MESSAGE,
    ReceptionAccessDeniedError,
    ReceptionConflictError,
    ReceptionInputError,
    booked_rooms,
    broadcast_clinician_delay,
    call_to_room,
    issue_display_device,
    mark_arrived,
    revoke_display_device,
    undo_arrival,
    update_room_status,
)
from apps.scheduling.reception_queries import (
    reception_practitioners,
    view_reception_day,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import date
    from uuid import UUID

    from django.http import HttpRequest

TOKEN_PATTERN: Final = re.compile(r"[A-Za-z0-9_-]{43}")
RECENT_CALLS: Final = 3
DEVICE_COOKIE: Final = "clinic_display_device"
DISPLAY_PATH: Final = "/waiting-display/"
COMMON: Final = frozenset({"csrfmiddlewaretoken", "intent", "day"})
ACTION_FIELDS: Final = {
    "view": frozenset(),
    "undo": frozenset({"queue_entry_id", "expected_revision"}),
    "no_show": frozenset({"appointment_id", "expected_revision", "command_id"}),
    "arrive": frozenset(
        {
            "appointment_id",
            "location_id",
            "expected_revision",
            "command_id",
        }
    ),
    "call": frozenset({"queue_entry_id", "room_id", "unit", "expected_revision"}),
    "room": frozenset({"room_id", "unit", "state", "expected_revision"}),
    "delay": frozenset({"practitioner_id", "minutes", "expected_revision"}),
    "issue_device": frozenset(),
    "revoke_device": frozenset({"device_id"}),
}


class ReceptionForm(forms.Form):
    """Bound each scalar and reject unknown fields before calling any service."""

    intent = forms.ChoiceField(choices=[(key, key) for key in ACTION_FIELDS])
    day = forms.DateField(input_formats=["%Y-%m-%d"], required=False)
    appointment_id = forms.UUIDField(required=False)
    location_id = forms.UUIDField(required=False)
    queue_entry_id = forms.UUIDField(required=False)
    room_id = forms.UUIDField(required=False)
    command_id = forms.UUIDField(required=False)
    practitioner_id = forms.UUIDField(required=False)
    device_id = forms.UUIDField(required=False)
    unit = forms.IntegerField(min_value=1, max_value=64, required=False)
    expected_revision = forms.IntegerField(
        min_value=0, max_value=2**31 - 1, required=False
    )
    minutes = forms.IntegerField(min_value=0, max_value=720, required=False)
    state = forms.ChoiceField(
        choices=[
            ("available", "Available"),
            ("cleaning", "Cleaning"),
            ("unavailable", "Unavailable"),
        ],
        required=False,
    )


def reception_url(clinic_id: UUID) -> str:
    """Safe continuation contains the clinic only."""
    return reverse("scheduling:reception", kwargs={"clinic_id": clinic_id})


def _render(
    request: HttpRequest,
    clinic_id: UUID,
    *,
    day: date | None = None,
    feedback: tuple[str, str] = ("", ""),
    token: str = "",
) -> HttpResponseBase:
    error, outcome = feedback
    template = (
        "scheduling/partials/reception_board.html"
        if request.headers.get("HX-Request") == "true"
        else "scheduling/reception.html"
    )
    screen = view_reception_day(clinic_id=clinic_id, day=day)
    practitioners = reception_practitioners(clinic_id=clinic_id)
    delays = {delay.practitioner_id: delay for delay in screen.delays}
    try:
        require_permission("appointment.move", clinic_id=clinic_id)
        can_manage_reception = True
    except CurrentActorError:
        can_manage_reception = False
    delay_rows = tuple(
        {
            "id": practitioner_id,
            "label": label,
            "minutes": (
                delays[practitioner_id].minutes if practitioner_id in delays else 0
            ),
            "revision": (
                delays[practitioner_id].revision if practitioner_id in delays else 0
            ),
        }
        for practitioner_id, label in practitioners
    )
    labels = dict(practitioners)
    tickets = {entry.appointment_id: entry.ticket_code for entry in screen.queue}
    arrivals = tuple(
        (
            row,
            labels.get(row.appointment.practitioner_id),
            tickets.get(row.appointment.pk),
        )
        for row in screen.arrivals
    )
    first_arrival = next(
        (
            row.appointment.pk
            for row in screen.arrivals
            if row.can_arrive and screen.locations
        ),
        None,
    )
    # A clinic counts its positions through, so they are the order of arrival at
    # every desk. Then the calls, the latest first; the page folds the older ones.
    waiting = sorted(
        (entry for entry in screen.queue if entry.state == "waiting"),
        key=lambda entry: entry.position,
    )
    calls = sorted(
        (entry for entry in screen.queue if entry.state != "waiting"),
        key=lambda entry: (entry.called_at or entry.created_at, entry.position),
        reverse=True,
    )
    next_call = waiting[0].pk if waiting else None
    bindings = booked_rooms(
        clinic_id=clinic_id,
        appointment_ids=tuple(entry.appointment_id for entry in waiting),
    )
    active = {item.room.pk for item in screen.rooms}
    # An empty reservation list after filtering isn't an unbound ticket.
    for appointment, rooms in bindings.items():
        bindings[appointment] = [room for room in rooms if room[0] in active]
    queue_rows = [
        (
            entry,
            labels.get(entry.appointment.practitioner_id),
            bindings.get(entry.appointment_id),
        )
        for entry in (*waiting, *calls)
    ]
    locations = {location.pk for location in screen.locations}
    locations.update(entry.location_id for entry in screen.queue)
    return render(
        request,
        template,
        {
            "screen": screen,
            "arrivals": arrivals,
            "visit_count": len(arrivals),
            "waiting_count": len(waiting),
            "queue": (*waiting, *calls),
            "queue_rows": queue_rows,
            "single_rooms": {
                item.room.pk for item in screen.rooms if item.room.capacity == 1
            },
            "older_from": len(waiting) + RECENT_CALLS,
            "older_calls": max(0, len(calls) - RECENT_CALLS),
            "first_arrival": first_arrival,
            "next_call": next_call,
            "first_call": next_call if screen.rooms else None,
            "several_locations": len(locations) > 1,
            "active_delays": [row for row in delay_rows if row["minutes"]],
            "delay_rows": delay_rows,
            "can_manage_reception": can_manage_reception,
            "clinic_id": clinic_id,
            "action_url": reception_url(clinic_id),
            "error": error,
            "outcome": outcome,
            "issued_token": token,
            "realtime_enabled": settings.REALTIME_ENABLED,
            "realtime_polling": settings.REALTIME_POLLING_FALLBACK,
        },
        status=409 if error else 200,
    )


def _validate_action(form: ReceptionForm) -> None:
    data = form.cleaned_data
    intent = data["intent"]
    for name in ACTION_FIELDS[intent]:
        if data.get(name) is None or data.get(name) == "":
            raise ReceptionInputError


def _outcome(form: ReceptionForm, clinic_id: UUID) -> str:
    data = form.cleaned_data
    if data["intent"] == "undo":
        entry = QueueEntry.objects.select_related("appointment__patient").get(
            clinic_id=clinic_id, pk=data["queue_entry_id"]
        )
        return named(
            entry.appointment,
            str(_("Arrival undone. The appointment is scheduled again.")),
        )
    if data["intent"] in {"arrive", "no_show"}:
        visit = Appointment.objects.select_related("patient").get(
            clinic_id=clinic_id, pk=data["appointment_id"]
        )
        text = (
            _("Arrival recorded.")
            if data["intent"] == "arrive"
            else _("No-show recorded.")
        )
        return named(visit, str(text))
    return str(_("Reception updated."))


def _perform(form: ReceptionForm, clinic_id: UUID) -> str:
    _validate_action(form)
    data = form.cleaned_data
    intent = data["intent"]
    match intent:
        case "undo":
            status = undo_arrival(
                clinic_id=clinic_id,
                queue_entry_id=data["queue_entry_id"],
                expected_revision=data["expected_revision"],
            )
            if status != "scheduled":
                raise ReceptionConflictError(
                    str(
                        _(
                            "This arrival was already undone. The appointment has "
                            "changed since then. Check the current queue and agenda."
                        )
                    )
                )
        case "arrive":
            mark_arrived(
                clinic_id=clinic_id,
                appointment_id=data["appointment_id"],
                location_id=data["location_id"],
                expected_revision=data["expected_revision"],
                command_id=data["command_id"],
            )
        case "no_show":
            mark_no_show(
                clinic_id=clinic_id,
                appointment_id=data["appointment_id"],
                expected_revision=data["expected_revision"],
                command_id=data["command_id"],
            )
        case "call":
            call_to_room(
                clinic_id=clinic_id,
                queue_entry_id=data["queue_entry_id"],
                room_id=data["room_id"],
                room_unit=data["unit"],
                expected_revision=data["expected_revision"],
            )
        case "room":
            update_room_status(
                clinic_id=clinic_id,
                room_id=data["room_id"],
                unit=data["unit"],
                state=data["state"],
                expected_revision=data["expected_revision"],
            )
        case "delay":
            broadcast_clinician_delay(
                clinic_id=clinic_id,
                practitioner_id=data["practitioner_id"],
                minutes=data["minutes"],
                expected_revision=data["expected_revision"],
            )
        case "issue_device":
            return issue_display_device(clinic_id=clinic_id).token
        case "revoke_device":
            revoke_display_device(clinic_id=clinic_id, device_id=data["device_id"])
    return ""


def _room_was_retired(form: ReceptionForm, clinic_id: UUID) -> bool:
    """Tell a room retired since the page was opened from an unknown selector."""
    data = form.cleaned_data
    if data["intent"] == "call":
        if not QueueEntry.objects.filter(
            pk=data["queue_entry_id"], clinic_id=clinic_id
        ).exists():
            return False
    elif data["intent"] != "room":
        return False
    return Resource.objects.filter(
        pk=data["room_id"], clinic_id=clinic_id, kind="room", active=False
    ).exists()


@contextmanager
def _naming_a_retired_room(form: ReceptionForm, clinic_id: UUID) -> Iterator[None]:
    """Refuse it in words, like every other change since the page was opened."""
    try:
        yield
    except ReceptionAccessDeniedError as error:
        if not _room_was_retired(form, clinic_id):
            raise
        raise ReceptionConflictError(str(_("Room unavailable"))) from error


@privileged_totp_required(reception_url)
@require_http_methods(["GET", "POST"])
def reception_view(request: HttpRequest, clinic_id: UUID) -> HttpResponseBase:
    """Run native reception forms with application-state-preserving refusals."""
    try:
        if request.method == "GET":
            return _render(request, clinic_id)
        intent = request.POST.get("intent", "")
        allowed = ACTION_FIELDS.get(intent)
        if (
            allowed is None
            or set(request.POST) - (COMMON | allowed)
            or any(len(request.POST.getlist(key)) != 1 for key in request.POST)
        ):
            raise Http404
        form = ReceptionForm(request.POST)
        if not form.is_valid():
            raise Http404
        if intent == "view":
            return _render(request, clinic_id, day=form.cleaned_data["day"])
        # Rendering authority is checked before a write, not after committing it.
        screen = view_reception_day(clinic_id=clinic_id, day=form.cleaned_data["day"])
        if intent != "no_show" and not screen.is_today:
            return _render(
                request,
                clinic_id,
                day=screen.day,
                feedback=(
                    str(OTHER_DAY_MESSAGE),
                    "",
                ),
            )
        try:
            with _naming_a_retired_room(form, clinic_id):
                token = _perform(form, clinic_id)
        except (ReceptionConflictError, AppointmentLifecycleError) as error:
            return _render(
                request,
                clinic_id,
                day=form.cleaned_data["day"],
                feedback=(str(error.message), ""),
            )
        if token:
            return _render(
                request, clinic_id, day=form.cleaned_data["day"], token=token
            )
        return _render(
            request, clinic_id, day=screen.day, feedback=("", _outcome(form, clinic_id))
        )
    except (
        ReceptionAccessDeniedError,
        ReceptionInputError,
        AppointmentAccessDeniedError,
        AppointmentLifecycleInputError,
    ) as error:
        raise Http404 from error


@csrf_exempt
@require_http_methods(["GET", "POST"])
def waiting_display(request: HttpRequest) -> HttpResponseBase:
    """Authenticate device possession only; a staff cookie confers no authority."""
    raw = request.COOKIES.get(DEVICE_COOKIE, "")
    if request.method == "POST":
        raw = request.POST.get("device_token", "")
        if (
            set(request.POST) != {"device_token"}
            or len(request.POST.getlist("device_token")) != 1
        ):
            raw = ""
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        raw = authorization.removeprefix("Bearer ")
    digest = (
        hashlib.sha256(raw.encode("ascii")).hexdigest()
        if TOKEN_PATTERN.fullmatch(raw)
        else "0" * 64
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT clinic_app.reception_display(%s)", [digest])
        row = cursor.fetchone()
    projection = None if row is None or row[0] is None else json.loads(row[0])
    connected = projection is not None
    response = render(
        request,
        "scheduling/waiting_display.html",
        {
            "connected": connected,
            "tickets": () if projection is None else projection["tickets"],
        },
        status=200 if connected else 403,
    )
    response["Cache-Control"] = "no-store, private"
    response["Referrer-Policy"] = "no-referrer"
    if connected and request.method == "POST":
        response.set_cookie(
            DEVICE_COOKIE,
            raw,
            max_age=86400,
            httponly=True,
            secure=request.is_secure(),
            samesite="Strict",
            path=DISPLAY_PATH,
        )
    return response
