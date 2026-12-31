"""Todo 24 agenda board: views, server-side filters, saved views and actions.

The board is the todo 23 HTMX grid widened to day (professionals, rooms and
equipment), week (one lane), month (counts) and list. URLs carry only the
clinic, view and civil date; filters live in the session, saved views in
``identity.saved_views``, and every record selector in a POST body. Refusals
are the unknown-clinic 404 with no session or record write.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from queue import Queue
from threading import Barrier, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

import pytest
from apps.core.patient_context import SESSION_PREFIX
from apps.identity.models import User, UserClinicRole
from apps.identity.saved_views import SavedViewRecord
from apps.identity.templatetags.clinic_locale import day_words, visit_state
from apps.intake.models import PatientClinicEnrollment
from apps.scheduling import agenda_board
from apps.scheduling.agenda_board import (
    CROSS_ORGANIZATION_BUSY,
    AgendaFilters,
    BoardLane,
    DayCount,
    view_agenda_board,
)
from apps.scheduling.agenda_board_presenter import (
    filters_from_session,
    month_weeks,
    saved_params,
    saved_views,
    session_key,
)
from apps.scheduling.agenda_board_views import (
    TAKEN_MESSAGE,
)
from apps.scheduling.models import Appointment
from apps.scheduling.resource_definitions import ResourceInput, create_resource
from apps.scheduling.services import (
    AppointmentLocalRange,
    create_appointment,
    create_availability,
)
from apps.tenancy.db import tenant_context
from django.db import connection, connections, transaction
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext

from auth.stepup_test_support import create_role_actor
from core.test_ui_api import _signed_in
from identity.permission_support import owner_context
from otp_test_support import OTP_RAW_CREDENTIAL, runtime_role
from patient_http_support import (
    audit_event_types,
    receptionist_client,
    verified_physician_client,
)
from scheduling.appointment_http_support import (
    AGENDA_VIEWED_EVENT,
    agenda_at_url,
    seed_enrollment,
)
from scheduling.appointment_service_support import (
    create_synthetic_appointment,
    seed_appointment_setup,
)
from scheduling.test_agenda_board_layout import _board as _laid_out
from scheduling.test_resource_role_matrix import _verified_client
from scheduling.test_resources import _catalog

if TYPE_CHECKING:
    from django.test import Client

    from rbac_fixtures import RbacGraph
    from scheduling.appointment_service_support import AppointmentSetup

pytestmark = pytest.mark.django_db(transaction=True)

DAY: Final = "2035-06-02"
ROOM: Final = "Sala Sintetica Board"
EQUIPMENT: Final = "Ultrassom Sintetico Board"


class _Values(HTMLParser):
    """Collect the values of one named input (opaque ids in POST forms)."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name
        self.values: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if tag == "input" and found.get("name") == self.name:
            self.values.append(found.get("value") or "")


def _values(body: bytes, name: str) -> list[str]:
    parser = _Values(name)
    parser.feed(body.decode())
    return parser.values


def _grid(clinic_id: UUID, day: str = DAY) -> str:
    return f"/scheduling/clinics/{clinic_id}/agenda/grid/{day}/"


def _board(clinic_id: UUID, view: str, day: str = DAY) -> str:
    return f"/scheduling/clinics/{clinic_id}/agenda/board/{view}/{day}/"


def _action(clinic_id: UUID) -> str:
    return f"/scheduling/clinics/{clinic_id}/agenda/grid/action/"


def _world(graph: RbacGraph) -> tuple[Client, User, AppointmentSetup, Appointment]:
    client, receptionist = receptionist_client(graph)
    setup = seed_appointment_setup(graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        booked = create_synthetic_appointment(setup)
        booked.refresh_from_db()
        create_resource(
            clinic_id=setup.clinic_id,
            content=ResourceInput(name=ROOM, kind="room"),
        )
        create_resource(
            clinic_id=setup.clinic_id,
            content=ResourceInput(name=EQUIPMENT, kind="equipment"),
        )
    return client, receptionist, setup, booked


def _pin(client: Client, clinic_id: UUID, enrollment_id: UUID) -> None:
    with runtime_role():
        session = client.session
        session[f"{SESSION_PREFIX}{clinic_id}"] = str(enrollment_id)
        session.save()


def _reload(setup: AppointmentSetup, pk: UUID) -> Appointment:
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        return Appointment.objects.get(pk=pk)


def _transition(booked: Appointment, intent: str, **extra: str) -> dict[str, str]:
    return {
        "intent": intent,
        "view": "list",
        "day": DAY,
        "appointment_id": str(booked.pk),
        "expected_revision": str(booked.revision),
        "command_id": str(uuid4()),
    } | extra


def _hold(practitioner: UUID, start: str = "10:30", **extra: str) -> dict[str, str]:
    return {
        "intent": "hold",
        "view": "day",
        "day": DAY,
        "practitioner": str(practitioner),
        "start": start,
        "duration": "30",
        "idempotency_key": str(uuid4()),
    } | extra


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


@pytest.mark.usefixtures("visit_day")
def test_every_view_renders_the_authorized_board_once_without_url_selectors(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist, setup, booked = _world(rbac_graph)
    before = audit_event_types(rbac_graph, receptionist.pk)
    with runtime_role():
        pages = {
            "day": client.get(_grid(setup.clinic_id)),
            "week": client.get(_board(setup.clinic_id, "week")),
            "month": client.get(_board(setup.clinic_id, "month")),
            "list": client.get(_board(setup.clinic_id, "list")),
        }
    for view, page in pages.items():
        assert page.status_code == 200, view
        assert str(booked.pk).encode() not in page.request["PATH_INFO"].encode()
        assert b"2000-01-02" not in page.content, view
        assert f'data-view="{view}"'.encode() in page.content, view
    day = pages["day"].content
    assert ROOM.encode() in day
    assert EQUIPMENT.encode() in day
    assert f'data-appointment="{booked.pk}"'.encode() in day
    assert b"data-book" in day
    assert gettext("Busy (other unit)").encode() not in day
    assert f'data-appointment="{booked.pk}"'.encode() in pages["week"].content
    assert b'href="/scheduling/clinics/' in pages["month"].content
    assert f"/agenda/grid/{DAY}/".encode() in pages["month"].content
    assert gettext("Mark arrived").encode() in pages["list"].content
    assert b"Synthetic Booking Persona" in pages["list"].content
    after = audit_event_types(rbac_graph, receptionist.pk)
    assert after[len(before) :].count(AGENDA_VIEWED_EVENT) == len(pages)


@pytest.mark.parametrize(("view", "budget"), [("day", 56), ("week", 56), ("list", 55)])
def test_full_agenda_board_query_budget(
    rbac_graph: RbacGraph, view: str, budget: int
) -> None:
    """Pin the whole signed-in GET, not just the board service's queries."""
    client, _, setup, booked = _world(rbac_graph)
    url = _board(setup.clinic_id, view)
    with runtime_role():
        # Remember the clinic first, so a framework session write is not
        # counted. Keep the live session inventory touch inside the budget.
        assert client.get(url).status_code == 200
        with CaptureQueriesContext(connection) as captured:
            page = client.get(url)
    assert page.status_code == 200
    assert f'value="{booked.pk}"'.encode() in page.content
    assert not page.wsgi_request.session.modified
    # Includes the tenant transactions and two cleanup batches, shell, read
    # audit and the name decrypt. Day and week also read occupancy.
    assert len(captured) == budget
    assert sum("clinic_app.protected_decrypt(" in q["sql"] for q in captured) == 1
    # Route authorization, clinic discovery, then fresh selected-clinic grants.
    assert sum("clinic_app.has_permission(candidate" in q["sql"] for q in captured) == 3
    assert sum("FOR NO KEY UPDATE SKIP LOCKED" in q["sql"] for q in captured) == 1


def test_owner_reads_the_board_without_booking_or_lifecycle_hooks(
    rbac_graph: RbacGraph,
) -> None:
    _, _, setup, booked = _world(rbac_graph)
    owner = create_role_actor(rbac_graph, UserClinicRole.Role.OWNER)
    client = _verified_client(owner)
    with runtime_role():
        page = client.get(_board(setup.clinic_id, "list"))
    assert page.status_code == 200
    assert b"Synthetic Booking Persona" in page.content
    assert b"data-book" not in page.content
    assert gettext("Mark arrived").encode() not in page.content
    legacy_move_selector = f'value="{booked.pk}"'.encode()
    assert legacy_move_selector in page.content


def test_a_physician_sees_only_their_own_lane(rbac_graph: RbacGraph) -> None:
    _, _, setup, booked = _world(rbac_graph)
    client = verified_physician_client(rbac_graph)
    with runtime_role(), tenant_context(rbac_graph.physician, setup.organization_id):
        board = view_agenda_board(clinic_id=setup.clinic_id, view="day", date=DAY)
    assert [lane.lane_id for lane in board.professionals] == [rbac_graph.physician]
    assert board.own_practitioner == rbac_graph.physician
    with runtime_role():
        page = client.get(_grid(setup.clinic_id))
    assert page.status_code == 200
    assert f'data-appointment="{booked.pk}"'.encode() not in page.content


def test_a_physician_never_receives_another_lanes_appointment(
    rbac_graph: RbacGraph,
) -> None:
    _, _, setup, _ = _world(rbac_graph)
    colleague = create_role_actor(rbac_graph, UserClinicRole.Role.PHYSICIAN)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        create_availability(
            clinic_id=setup.clinic_id,
            practitioner_id=colleague.pk,
            start_local=f"{DAY}T11:00",
            end_local=f"{DAY}T12:00",
            idempotency_key=uuid4(),
        )
        foreign = create_appointment(
            clinic_id=setup.clinic_id,
            enrollment_id=setup.enrollment_id,
            practitioner_id=colleague.pk,
            local_range=AppointmentLocalRange(f"{DAY}T11:00", f"{DAY}T12:00"),
            idempotency_key=uuid4(),
        )
    client = verified_physician_client(rbac_graph)
    with runtime_role():
        pages = {
            "day": client.get(_grid(setup.clinic_id)),
            "week": client.get(_board(setup.clinic_id, "week")),
            "list": client.get(_board(setup.clinic_id, "list")),
        }
    for view, page in pages.items():
        assert page.status_code == 200, view
        assert str(foreign.pk).encode() not in page.content, view


def _head(body: bytes) -> str:
    [head] = re.findall(
        r'<header class="page-head agenda-head">(.*?)</header>',
        body.decode(),
        re.DOTALL,
    )
    return str(head)


def _outline(head: str) -> list[tuple[str, str]]:
    """Each part of a page head and its class, in reading order."""
    return re.findall(r'<(h1|h2|nav|ul|p|div)\b[^>]*?class="([^"]+)"', head)


def test_the_boards_share_the_page_head_of_the_list(rbac_graph: RbacGraph) -> None:
    client, _, setup, _ = _world(rbac_graph)
    owner = _verified_client(
        create_role_actor(rbac_graph, UserClinicRole.Role.OWNER),
    )
    views = ("day", "week", "month", "list")
    with runtime_role():
        listed = client.get(agenda_at_url(setup.clinic_id, "day", DAY))
        boards = {view: client.get(_board(setup.clinic_id, view)) for view in views}
        read_only = owner.get(_board(setup.clinic_id, "list"))

    expected = _outline(_head(listed.content))
    assert expected
    for view, page in boards.items():
        head = _head(page.content)
        assert _outline(head) == expected, view
        switch = re.findall(
            r'<a class="segmented-option" href="([^"]+)"( aria-current="page")?>'
            r"([^<]+)</a>",
            head,
        )
        assert [(label, bool(current)) for _, current, label in switch] == [
            (gettext(name), name.lower() == view)
            for name in ("Day", "Week", "Month", "List")
        ]
        assert [href for href, _, _ in switch] == [
            _grid(setup.clinic_id),
            *(_board(setup.clinic_id, other) for other in views[1:]),
        ]
        registry = f"/intake/clinics/{setup.clinic_id}/patients/"
        assert re.findall(r'<a class="button" href="([^"]+)"', head) == [registry]
    assert day_words(DAY) in _head(boards["day"].content)
    # The owner may read the board and not book on it.
    assert gettext("Book appointment") not in _head(read_only.content)


@pytest.mark.usefixtures("visit_day")
def test_the_board_list_reads_late_like_every_other_screen(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, setup, booked = _world(rbac_graph)
    clock = SimpleNamespace(**vars(timezone))
    with runtime_role():
        before = client.get(_board(setup.clinic_id, "list"))
        clock.now = lambda: datetime(2035, 6, 2, 23, 0, tzinfo=UTC)
        monkeypatch.setattr(agenda_board, "timezone", clock)
        after = client.get(_board(setup.clinic_id, "list"))

    def state(body: bytes) -> str:
        [cell] = re.findall(
            r'<td role="cell" class="agenda-state">(.*?)</td>', body.decode(), re.DOTALL
        )
        return " ".join(strip_tags(cell).split())

    assert state(before.content) == gettext("Scheduled")
    assert state(after.content) == visit_state("scheduled", late=True).word
    page = after.content.decode()
    assert day_words(DAY) in page
    assert gettext("No action available") not in page
    # The focus finds its way back by id after a refresh.
    for control in ("move", "arrive", "cancel"):
        assert page.count(f'id="agenda-{control}-{booked.pk}"') == 1


def test_the_month_names_its_counts_and_fills_in_today() -> None:
    today, busy = date(2035, 6, 2), date(2035, 6, 14)
    board = replace(
        _laid_out(
            (),
            view="month",
            days=tuple(date(2035, 6, day) for day in range(1, 31)),
            counts=(DayCount(busy, 3),),
        ),
        first_day=date(2035, 6, 1),
        last_day=date(2035, 6, 30),
    )
    markup = render_to_string(
        "scheduling/partials/agenda_board_month.html",
        {
            "board": board,
            "weeks": month_weeks(uuid4(), board, today.isoformat()),
        },
    )
    cells = {
        day: cell
        for cell, day in re.findall(
            r'(<td class="agenda-month-day[^>]*>.*?datetime="([^"]+)".*?</td>)',
            markup,
            re.DOTALL,
        )
    }
    assert len(cells) == 30
    busy_cell = cells[busy.isoformat()]
    assert '<span aria-hidden="true">3</span>' in busy_cell
    assert '<span class="visually-hidden">3 consultas</span>' in busy_cell
    assert strip_tags(cells["2035-06-15"]).strip().endswith(gettext("No appointment"))
    assert markup.count('aria-current="date"') == 1
    assert markup.count("agenda-month-day--today") == 1


def test_a_saved_view_names_the_professional_and_keeps_a_room_as_typed() -> None:
    doctor, room = uuid4(), uuid4()
    board = _laid_out(
        (
            BoardLane("practitioner", doctor, "helena.prado"),
            BoardLane("room", room, "sala.dois"),
        )
    )
    records = tuple(
        SavedViewRecord(uuid4(), "agenda", saved_params("week", filters))
        for filters in (
            AgendaFilters(professional_id=doctor),
            AgendaFilters(resource_id=room),
            AgendaFilters(professional_id=uuid4()),
        )
    )
    assert [view.label for view in saved_views(records, board)] == [
        f"{gettext('Week')} · Helena Prado",
        f"{gettext('Week')} · sala.dois",
        f"{gettext('Week')} · {gettext('Unavailable')}",
    ]


# --------------------------------------------------------------------------
# Filters, saved views and unit
# --------------------------------------------------------------------------


def test_filters_are_kept_server_side_and_a_hidden_booking_still_occupies(
    rbac_graph: RbacGraph,
) -> None:
    client, _, setup, booked = _world(rbac_graph)
    with runtime_role():
        applied = client.post(
            _grid(setup.clinic_id), {"intent": "filter", "status": "cancelled"}
        )
        filtered = client.get(_grid(setup.clinic_id))
        stored = filters_from_session(client.session.get(session_key(setup.clinic_id)))
    assert applied.status_code == 303
    assert applied["Location"] == _grid(setup.clinic_id)
    assert stored == AgendaFilters(status="cancelled")
    assert f'data-appointment="{booked.pk}"'.encode() not in filtered.content
    assert gettext("Busy").encode() in filtered.content
    assert b'<option value="cancelled" selected>' in filtered.content
    with runtime_role():
        cleared = client.post(_grid(setup.clinic_id), {"intent": "clear"})
        again = client.get(_grid(setup.clinic_id))
    assert cleared.status_code == 303
    assert f'data-appointment="{booked.pk}"'.encode() in again.content


def test_saved_views_reopen_their_filters_and_archive(rbac_graph: RbacGraph) -> None:
    client, _, setup, _ = _world(rbac_graph)
    professional = str(setup.practitioner_id)
    with runtime_role():
        client.post(
            _board(setup.clinic_id, "week"),
            {"intent": "filter", "professional": professional, "status": "in_progress"},
        )
        saved = client.post(_board(setup.clinic_id, "week"), {"intent": "save"})
        client.post(_board(setup.clinic_id, "week"), {"intent": "clear"})
        page = client.get(_board(setup.clinic_id, "week"))
    assert saved.status_code == 303
    [view_id] = _values(page.content, "saved_view")
    assert gettext("Week").encode() in page.content
    with runtime_role():
        opened = client.post(
            _board(setup.clinic_id, "day"), {"intent": "open", "saved_view": view_id}
        )
        stored = filters_from_session(client.session.get(session_key(setup.clinic_id)))
        archived = client.post(
            _grid(setup.clinic_id), {"intent": "archive", "saved_view": view_id}
        )
        gone = client.post(
            _grid(setup.clinic_id), {"intent": "open", "saved_view": view_id}
        )
    assert opened.status_code == 303
    assert opened["Location"] == _board(setup.clinic_id, "week")
    assert stored == AgendaFilters(
        professional_id=setup.practitioner_id, status="in_progress"
    )
    assert archived.status_code == 303
    assert gone.status_code == 404


def test_the_unit_filter_opens_the_same_view_of_another_clinic(
    rbac_graph: RbacGraph,
) -> None:
    client, _, setup, _ = _world(rbac_graph)
    with runtime_role():
        moved = client.post(
            _board(setup.clinic_id, "month"),
            {"intent": "unit", "unit": str(rbac_graph.clinic_b)},
        )
    assert moved.status_code == 303
    assert moved["Location"] == _board(rbac_graph.clinic_b, "month")


def test_other_unit_capacity_is_busy_without_any_patient_detail(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist, setup, _ = _world(rbac_graph)
    with transaction.atomic(), owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.create(
            organization_id=rbac_graph.organization_a,
            clinic_id=rbac_graph.clinic_b,
            user_id=rbac_graph.physician,
            role=UserClinicRole.Role.PHYSICIAN,
        )
        UserClinicRole.objects.create(
            organization_id=rbac_graph.organization_a,
            clinic_id=rbac_graph.clinic_b,
            user_id=rbac_graph.shared_user,
            role=UserClinicRole.Role.RECEPTIONIST,
        )
    with runtime_role(), tenant_context(rbac_graph.shared_user, setup.organization_id):
        enrollment = PatientClinicEnrollment.objects.create(
            organization_id=rbac_graph.organization_a,
            clinic_id=rbac_graph.clinic_b,
            patient_id=setup.patient_id,
            idempotency_key=uuid4(),
            create_fingerprint=b"u" * 32,
        )
        create_availability(
            clinic_id=rbac_graph.clinic_b,
            practitioner_id=rbac_graph.physician,
            start_local=f"{DAY}T14:00",
            end_local=f"{DAY}T16:00",
            idempotency_key=uuid4(),
        )
        create_appointment(
            clinic_id=rbac_graph.clinic_b,
            enrollment_id=enrollment.pk,
            practitioner_id=rbac_graph.physician,
            local_range=AppointmentLocalRange(f"{DAY}T14:00", f"{DAY}T15:00"),
            idempotency_key=uuid4(),
        )
    with runtime_role():
        page = client.get(_grid(setup.clinic_id))
    assert page.status_code == 200
    assert gettext("Busy (other unit)").encode() in page.content
    only_the_local_booking_is_named = 1
    assert (
        page.content.count(b"Synthetic Booking Persona")
        == only_the_local_booking_is_named
    )
    with runtime_role(), tenant_context(receptionist.pk, setup.organization_id):
        board = view_agenda_board(clinic_id=setup.clinic_id, view="day", date=DAY)
    other = [busy for busy in board.occupancy if busy.other_unit]
    assert [(busy.lane_id, busy.start_local) for busy in other] == [
        (rbac_graph.physician, f"{DAY}T14:00")
    ]
    assert CROSS_ORGANIZATION_BUSY is False


# --------------------------------------------------------------------------
# Actions: hold -> confirm, lifecycle, conflicts and the slot finder
# --------------------------------------------------------------------------


def test_a_hold_for_the_patient_in_context_is_confirmed_from_the_board(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist, setup, _ = _world(rbac_graph)
    _pin(client, setup.clinic_id, setup.enrollment_id)
    with runtime_role():
        held = client.post(
            _action(setup.clinic_id),
            _hold(setup.practitioner_id, expected_enrollment=str(setup.enrollment_id)),
            HTTP_HX_REQUEST="true",
        )
    assert held.status_code == 200
    assert b"<html" not in held.content
    with runtime_role(), tenant_context(receptionist.pk, setup.organization_id):
        hold = Appointment.objects.get(
            clinic_id=setup.clinic_id, status=Appointment.Status.HELD
        )
    assert hold.hold_expires_at is not None
    receipt = held.content.split(b'id="agenda-grid-announce"', 1)[1].split(
        b'id="agenda-grid-results"', 1
    )[0]
    assert gettext("Saved").encode() not in receipt
    assert b"Synthetic Booking Persona" in receipt
    assert b'value="confirm"' in receipt
    with runtime_role():
        ledger = client.get(
            f"/scheduling/clinics/{setup.clinic_id}/agenda/day/{DAY}/1/"
        )
    assert f'id="agenda-book-{hold.pk}"'.encode() in ledger.content
    assert gettext("Confirm booking").encode() in held.content
    with runtime_role():
        confirmed = client.post(
            _action(setup.clinic_id),
            _transition(hold, "confirm", view="day"),
            HTTP_HX_REQUEST="true",
        )
    assert confirmed.status_code == 200
    booked = gettext("Appointment booked for %(name)s.") % {
        "name": "Synthetic Booking Persona"
    }
    assert booked.encode() in confirmed.content
    assert _reload(setup, hold.pk).status == Appointment.Status.SCHEDULED
    events = audit_event_types(rbac_graph, receptionist.pk)
    assert "scheduling.appointment.held" in events
    assert "scheduling.appointment.booked" in events


def _racer(
    client: Client,
    url: str,
    data: dict[str, str | list[str]],
    gate: Barrier,
    outcomes: Queue[tuple[int, bytes]],
) -> None:
    try:
        with runtime_role():
            gate.wait(timeout=10)
            response = client.post(url, data, HTTP_HX_REQUEST="true")
        outcomes.put((response.status_code, response.content))
    finally:
        connections.close_all()


@pytest.mark.parametrize(
    ("intent", "status"), [("book", "scheduled"), ("hold", "held")]
)
def test_two_receptionists_racing_the_last_room_slot_book_once(
    rbac_graph: RbacGraph, resource_clock: object, intent: str, status: str
) -> None:
    del resource_clock
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        room, equipment, service = _catalog(setup)
    first, first_user = receptionist_client(rbac_graph)
    second, _ = receptionist_client(rbac_graph)
    rival = seed_enrollment(
        rbac_graph, setup.actor_id, setup.clinic_id, full_name="Sintetico Rival"
    )
    _pin(first, setup.clinic_id, setup.enrollment_id)
    _pin(second, setup.clinic_id, rival)
    gate = Barrier(2)
    outcomes: Queue[tuple[int, bytes]] = Queue()

    def payload(enrollment: UUID) -> dict[str, str | list[str]]:
        fields: dict[str, str | list[str]] = {
            **_hold(setup.practitioner_id, start="10:00", service=str(service.pk)),
            "intent": intent,
            "expected_enrollment": str(enrollment),
        }
        fields["resources"] = [str(room.pk), str(equipment.pk)]
        return fields

    url = _action(setup.clinic_id)
    without_service = payload(setup.enrollment_id)
    without_service["service"] = ""
    with runtime_role():
        refused = first.post(url, without_service, HTTP_HX_REQUEST="true")
    assert refused.context["notice"] == gettext(
        "Rooms and equipment are reserved only together with a service type."
    )
    threads = [
        Thread(
            target=_racer,
            args=(client, url, payload(enrollment), gate, outcomes),
        )
        for client, enrollment in ((first, setup.enrollment_id), (second, rival))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()
    results = [outcomes.get_nowait() for _ in threads]
    statuses = sorted(status for status, _ in results)
    assert statuses == [200, 409], statuses
    [(_, loser)] = [item for item in results if item[0] == 409]
    assert isinstance(loser, bytes)
    assert str(TAKEN_MESSAGE).encode() in loser
    with runtime_role(), tenant_context(first_user.pk, setup.organization_id):
        holds = list(
            Appointment.objects.filter(clinic_id=setup.clinic_id, status=status)
        )
    assert len(holds) == 1
    assert (holds[0].hold_expires_at is None) == (intent == "book")


@pytest.mark.usefixtures("visit_day")
def test_arrival_and_cancellation_post_body_selectors_from_the_list(
    rbac_graph: RbacGraph,
) -> None:
    client, _, setup, booked = _world(rbac_graph)
    with runtime_role():
        arrived = client.post(_action(setup.clinic_id), _transition(booked, "arrive"))
    assert arrived.status_code == 303
    assert arrived["Location"] == _board(setup.clinic_id, "list")
    with runtime_role():
        confirmation = client.get(arrived["Location"])
    assert confirmation.context["notice"].startswith("Synthetic Booking Persona")
    current = _reload(setup, booked.pk)
    assert current.status == Appointment.Status.ARRIVED
    with runtime_role():
        cancelled = client.post(
            _action(setup.clinic_id), _transition(current, "cancel")
        )
    assert cancelled.status_code == 303
    with runtime_role():
        confirmation = client.get(cancelled["Location"])
    assert confirmation.context["notice"].startswith("Synthetic Booking Persona")
    assert _reload(setup, booked.pk).status == Appointment.Status.CANCELLED


def test_the_slot_finder_lists_free_starts_for_one_movable_booking(
    rbac_graph: RbacGraph,
) -> None:
    client, _, setup, booked = _world(rbac_graph)
    find = {
        "intent": "find",
        "view": "day",
        "day": DAY,
        "appointment_id": str(booked.pk),
        "expected_revision": str(booked.revision),
        "duration": "60",
    }
    with runtime_role():
        options = client.post(_action(setup.clinic_id), find, HTTP_HX_REQUEST="true")
        native = client.post(_action(setup.clinic_id), find)
        unknown = client.post(
            _action(setup.clinic_id),
            find | {"appointment_id": str(uuid4())},
            HTTP_HX_REQUEST="true",
        )
    assert options.status_code == 200
    starts = re.findall(rb'<option value="(\d\d:\d\d)"', options.content)
    assert starts == [
        b"08:00",
        b"08:30",
        b"09:00",
        b"09:30",
        b"10:00",
        b"10:30",
        b"11:00",
    ]
    assert native.status_code == 200
    assert b"data-native-move-form" in native.content
    assert unknown.status_code == 404


# --------------------------------------------------------------------------
# Refusals: every exit is the unknown-clinic 404 with no side effect
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Typed UI API: POST agenda/board/ (body-only scope, closed filters)
# --------------------------------------------------------------------------


BOARD_API: Final = "/api/ui/v1/agenda/board/"


def test_the_board_api_answers_slots_and_appointments_without_extra_phi(
    rbac_graph: RbacGraph,
) -> None:
    _, receptionist, setup, booked = _world(rbac_graph)
    with runtime_role():
        api = _signed_in(receptionist.username, OTP_RAW_CREDENTIAL)
        answer = api.post(
            json.dumps({"clinic_id": str(setup.clinic_id), "view": "day", "date": DAY}),
            path=BOARD_API,
        )
    assert answer.status_code == 200
    body = json.loads(answer.content)
    assert set(body) == {
        "view",
        "anchor",
        "first_day",
        "last_day",
        "lanes",
        "slots",
        "appointments",
        "occupancy",
        "counts",
        "can_move",
        "can_book",
        "truncated",
    }
    [item] = body["appointments"]
    assert item["appointment_id"] == str(booked.pk)
    assert "birth_date" not in item
    assert b"2000-01-02" not in answer.content
    assert {lane["label"] for lane in body["lanes"]} >= {ROOM, EQUIPMENT}
