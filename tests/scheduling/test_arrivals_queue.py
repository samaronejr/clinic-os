"""Reception acceptance against real staff roles, RLS and database room guards."""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.analytics.services import refresh_metric
from apps.audit.models import AuditEvent
from apps.billing.models import Invoice
from apps.billing.services import create_invoice, issue_invoice
from apps.consent.services import publish_text
from apps.ehr.models import Encounter
from apps.ehr.services import (
    SOAP_FIELDS,
    ClinicalAccessDeniedError,
    create_draft,
    open_encounter,
    record_clinical_note,
)
from apps.ehr.services import publish_template as publish_soap_template
from apps.ehr.visit import end_visit, start_visit
from apps.identity.current_context import CurrentActorError, require_permission
from apps.intake.questionnaires import assign_for_appointment, publish_template
from apps.scheduling.appointment_lifecycle import (
    AppointmentLifecycleError,
    complete,
    start,
)
from apps.scheduling.models import (
    Appointment,
    AppointmentTransition,
    ClinicianDelay,
    DisplayDevice,
    QueueEntry,
    Resource,
    RoomStatus,
)
from apps.scheduling.reception import (
    OTHER_DAY_MESSAGE,
    ArrivalReadiness,
    ReceptionAccessDeniedError,
    ReceptionConflictError,
    ReceptionInputError,
    arrival_readiness,
    broadcast_clinician_delay,
    call_to_room,
    issue_display_device,
    mark_arrived,
    register_arrival,
    revoke_display_device,
    undo_arrival,
    update_room_status,
)
from apps.scheduling.reception_queries import view_reception_day
from apps.scheduling.resource_services import (
    ResourceInput,
    create_resource,
    retire_definition,
)
from apps.tenancy.db import tenant_context
from django.db import (
    DatabaseError,
    IntegrityError,
    connection,
    connections,
    transaction,
)
from django.template.loader import render_to_string
from django.test import Client
from django.utils.translation import gettext, pgettext

from analytics.test_metrics import metric_query
from identity.permission_support import owner_context, permission_actor
from patient_http_support import receptionist_client
from patient_service_support import runtime_role
from scheduling.appointment_service_support import (
    AppointmentSetup,
    create_synthetic_appointment,
    seed_appointment_setup,
)
from scheduling.lifecycle_world import pinned_clock
from scheduling.test_resource_rules import book
from scheduling.test_resources import _catalog

if TYPE_CHECKING:
    from uuid import UUID

    from pytest_django.fixtures import DjangoAssertNumQueries

    from rbac_fixtures import RbacGraph

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("visit_day"),
]


@dataclass(frozen=True, slots=True)
class ReceptionSetup:
    """Synthetic receptionist, appointment and two administrative resources."""

    booking: AppointmentSetup
    appointment: Appointment
    location: Resource
    room: Resource


def _setup(graph: RbacGraph) -> ReceptionSetup:
    booking = seed_appointment_setup(graph)
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        appointment = create_synthetic_appointment(booking)
        location = create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Synthetic reception", kind="location"),
        )
        room = create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Synthetic room", kind="room"),
        )
    return ReceptionSetup(booking, appointment, location, room)


def _arrive(setup: ReceptionSetup, *, command_id: UUID | None = None) -> QueueEntry:
    return mark_arrived(
        clinic_id=setup.booking.clinic_id,
        appointment_id=setup.appointment.pk,
        location_id=setup.location.pk,
        expected_revision=setup.appointment.revision,
        command_id=command_id or uuid4(),
    )


def _arrival_buttons(html: str) -> list[str]:
    """Return the opening tag of each button that offers to register an arrival."""
    words = re.escape(gettext("Register arrival"))
    return re.findall(rf"(<button[^>]*>){words}</button>", html)


def test_another_day_never_carries_or_withdraws_the_live_queue(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{booking.clinic_id}/reception/"
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        entry = _arrive(setup)
    with runtime_role():
        viewed = client.post(url, {"intent": "view", "day": "2035-06-03"})
        refused = client.post(
            url,
            {
                "day": "2035-06-03",
                "intent": "undo",
                "queue_entry_id": entry.pk,
                "expected_revision": entry.revision,
            },
        )
    assert viewed.status_code == 200
    assert not viewed.context["screen"].queue
    assert b"reception-queue" not in viewed.content
    assert b'name="queue_entry_id"' not in viewed.content
    assert refused.status_code == 409
    assert str(OTHER_DAY_MESSAGE).encode() in refused.content
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        entry.refresh_from_db()
        setup.appointment.refresh_from_db()
        assert (entry.state, setup.appointment.status) == ("waiting", "arrived")


# The visit's own day, June 2, begins at these instants in each clinic.
ZONE_DAYS = pytest.mark.parametrize(
    ("zone", "midnight"),
    [
        ("America/Sao_Paulo", datetime(2035, 6, 2, 3, tzinfo=UTC)),
        ("America/Manaus", datetime(2035, 6, 2, 4, tzinfo=UTC)),
    ],
    ids=["sao-paulo", "manaus"],
)


def _in_zone(rbac_graph: RbacGraph, zone: str) -> ReceptionSetup:
    setup = _setup(rbac_graph)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [str(setup.booking.organization_id)],
        )
        cursor.execute(
            "UPDATE clinic_app.identity_clinic SET timezone = %s WHERE id = %s",
            [zone, setup.booking.clinic_id],
        )
        assert cursor.rowcount == 1
    return setup


@ZONE_DAYS
@pytest.mark.parametrize("day", [1, 3])
def test_only_the_visit_day_gives_a_ticket_at_reception(
    rbac_graph: RbacGraph,
    superuser_database_url: str,
    zone: str,
    midnight: datetime,
    day: int,
) -> None:
    setup = _in_zone(rbac_graph, zone)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{booking.clinic_id}/reception/"
    visit = setup.appointment
    fields = {
        "intent": "arrive",
        "appointment_id": visit.pk,
        "command_id": uuid4(),
        "location_id": setup.location.pk,
        "expected_revision": visit.revision,
        "day": "2035-06-02",
    }
    other = midnight + (timedelta(days=1) if day == 3 else -timedelta(seconds=1))
    with pinned_clock(superuser_database_url, other):
        with runtime_role():
            stale = client.post(url, fields)
            forged = client.post(url, {**fields, "day": f"2035-06-{day:02d}"})
        assert stale.status_code == forged.status_code == 409
        assert stale.context["visit_count"] == 1
        assert not _arrival_buttons(stale.content.decode())
        assert stale.context["error"] == str(OTHER_DAY_MESSAGE)
        assert forged.context["error"] == str(
            OTHER_DAY_MESSAGE
            if day == 3
            else AppointmentLifecycleError.MESSAGES["arrival_day"]
        )
        with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
            visit.refresh_from_db()
            assert visit.status == "scheduled"
            assert not QueueEntry.objects.filter(appointment_id=visit.pk).exists()
    with pinned_clock(superuser_database_url, midnight), runtime_role():
        accepted = client.post(url, fields)
    assert accepted.status_code == 200
    assert "Synthetic Booking Persona" in accepted.context["outcome"]


def test_another_day_reads_back_its_finished_visits_without_the_queue(
    rbac_graph: RbacGraph, superuser_database_url: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        _arrive(setup)
    clinician = tenant_context(booking.practitioner_id, booking.organization_id)
    with runtime_role(), clinician:
        for step in (start, complete):
            setup.appointment.refresh_from_db()
            step(
                clinic_id=booking.clinic_id,
                appointment_id=setup.appointment.pk,
                expected_revision=setup.appointment.revision,
                command_id=uuid4(),
            )
    with (
        pinned_clock(superuser_database_url, datetime(2035, 6, 3, 12, tzinfo=UTC)),
        runtime_role(),
    ):
        past = client.post(
            f"/scheduling/clinics/{booking.clinic_id}/reception/",
            {"intent": "view", "day": "2035-06-02"},
        )
    assert past.status_code == 200
    assert past.context["visit_count"] == 1
    assert past.context["waiting_count"] == 0
    page = past.content.decode()
    assert "Synthetic Booking Persona" in page
    assert not re.findall(r'name="intent" value="(?!view)', page)


def _write_visit(setup: ReceptionSetup) -> None:
    """The booked physician starts the visit and saves its note."""
    booking = setup.booking
    clinic = booking.clinic_id
    clinician = tenant_context(booking.practitioner_id, booking.organization_id)
    with runtime_role(), clinician:
        encounter = start_visit(clinic_id=clinic, appointment_id=setup.appointment.pk)
        version = create_draft(
            clinic_id=clinic,
            encounter_id=encounter.pk,
            template_id=publish_soap_template(
                clinic_id=clinic,
                key="late-arrival",
                title="Consulta",
                prompts=dict.fromkeys(SOAP_FIELDS, "Texto"),
            ).pk,
        )
        saved = record_clinical_note(
            clinic_id=clinic,
            version_id=version.pk,
            expected_revision=version.revision,
            content=dict.fromkeys(SOAP_FIELDS, "Anotado no dia seguinte"),
        )
        assert saved.revision == version.revision + 1
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "in_progress"


@ZONE_DAYS
@pytest.mark.parametrize("surface", ["agenda", "board"])
def test_a_forgotten_arrival_lets_the_physician_write_without_a_ticket(
    rbac_graph: RbacGraph,
    superuser_database_url: str,
    zone: str,
    midnight: datetime,
    surface: str,
) -> None:
    setup = _in_zone(rbac_graph, zone)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    base = f"/scheduling/clinics/{booking.clinic_id}"
    pk = setup.appointment.pk
    fields = {
        "appointment_id": pk,
        "expected_revision": setup.appointment.revision,
        "command_id": uuid4(),
    }
    if surface == "agenda":
        page, offer = f"{base}/agenda/day/2035-06-02/1/", 'name="action" value="arrive"'
        action, fields["action"] = f"{base}/appointments/lifecycle/", "arrive"
    else:
        page, offer = (
            f"{base}/agenda/board/list/2035-06-02/",
            f'id="agenda-arrive-{pk}"',
        )
        action = f"{base}/agenda/grid/action/"
        fields |= {"day": "2035-06-02", "view": "list", "intent": "arrive"}
    sentence = str(AppointmentLifecycleError.MESSAGES["arrival_day"])

    before = midnight - timedelta(seconds=1)
    with pinned_clock(superuser_database_url, before), runtime_role():
        early = client.get(page)
        refused = client.post(action, fields)
    assert "Synthetic Booking Persona" in early.content.decode()
    assert offer not in early.content.decode()
    assert refused.status_code == 409
    assert sentence in refused.content.decode()

    with pinned_clock(superuser_database_url, midnight + timedelta(days=1)):
        with runtime_role():
            late = client.get(page)
            accepted = client.post(action, fields)
            told = client.get(accepted["Location"])
            desk = client.get(f"{base}/reception/")
            past = client.post(
                f"{base}/reception/", {"intent": "view", "day": "2035-06-02"}
            )
        assert offer in late.content.decode()
        assert accepted.status_code == 303
        answer = told.context["receipt" if surface == "agenda" else "notice"]
        assert answer.startswith("Synthetic Booking Persona")
        assert not desk.context["screen"].queue
        assert not past.context["screen"].queue
        assert not re.findall(r'name="intent" value="(?!view)', past.content.decode())
        with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
            setup.appointment.refresh_from_db()
            assert setup.appointment.status == "arrived"
            with pytest.raises(ReceptionConflictError):
                _arrive(setup)
            assert not QueueEntry.objects.filter(appointment_id=pk).exists()
        _write_visit(setup)


def _agenda_arrival(
    setup: ReceptionSetup, surface: str
) -> tuple[str, str, dict[str, str]]:
    """Return the page, the action and the fields of one agenda arrival button."""
    root = f"/scheduling/clinics/{setup.booking.clinic_id}"
    fields = {
        "appointment_id": str(setup.appointment.pk),
        "expected_revision": str(setup.appointment.revision),
        "command_id": str(uuid4()),
    }
    if surface == "day":
        page = f"{root}/agenda/day/2035-06-02/1/"
        return page, f"{root}/appointments/lifecycle/", {**fields, "action": "arrive"}
    fields |= {"intent": "arrive", "view": "list", "day": "2035-06-02"}
    page = f"{root}/agenda/board/list/2035-06-02/"
    if surface == "grid":
        fields["view"] = "day"
        page = f"{root}/agenda/grid/2035-06-02/"
    return page, f"{root}/agenda/grid/action/", fields


@pytest.mark.parametrize("surface", ["day", "list"])
def test_agenda_arrival_joins_the_only_queue_once_and_says_the_number(
    rbac_graph: RbacGraph, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    page, action, fields = _agenda_arrival(setup, surface)
    with runtime_role():
        shown = client.get(page)
        answers = [client.post(action, fields) for _ in range(2)]
        receipt = client.get(answers[-1]["Location"])
    assert b'name="location_id"' not in shown.content
    assert [answer.status_code for answer in answers] == [303, 303]
    with owner_context(booking.organization_id):
        entry = QueueEntry.objects.get(appointment_id=setup.appointment.pk)
        assert (entry.state, entry.location_id) == ("waiting", setup.location.pk)
        assert AppointmentTransition.objects.filter(to_status="arrived").count() == 1
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "arrived"
    said = gettext("Arrival recorded. Ticket %(ticket)s.") % {
        "ticket": entry.ticket_code
    }
    assert f"Synthetic Booking Persona · {said}".encode() in receipt.content


@pytest.mark.parametrize("surface", ["day", "list"])
def test_reception_undoes_an_agenda_arrival_like_its_own(
    rbac_graph: RbacGraph, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    reception = f"/scheduling/clinics/{booking.clinic_id}/reception/"
    _, action, fields = _agenda_arrival(setup, surface)
    with runtime_role():
        assert client.post(action, fields).status_code == 303
    with owner_context(booking.organization_id):
        first = QueueEntry.objects.get(appointment_id=setup.appointment.pk)
    with runtime_role():
        undone = client.post(
            reception,
            {
                "intent": "undo",
                "day": "2035-06-02",
                "queue_entry_id": str(first.pk),
                "expected_revision": str(first.revision),
            },
        )
        # The button pressed before the undo is not a new arrival.
        repeated = client.post(action, fields)
    assert undone.status_code == 200
    assert repeated.status_code == 409
    with owner_context(booking.organization_id):
        setup.appointment.refresh_from_db()
        first.refresh_from_db()
        assert (setup.appointment.status, first.state) == ("scheduled", "withdrawn")
        assert QueueEntry.objects.count() == 1
    _, action, fields = _agenda_arrival(setup, surface)
    with runtime_role():
        assert client.post(action, fields).status_code == 303
    with owner_context(booking.organization_id):
        second = QueueEntry.objects.exclude(state="withdrawn").get()
        assert second.ticket_code != first.ticket_code


@pytest.mark.parametrize("surface", ["day", "list", "grid"])
def test_agenda_arrival_needs_a_choice_between_several_desks(
    rbac_graph: RbacGraph, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        second = create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Upstairs desk", kind="location"),
        )
    client, _ = receptionist_client(rbac_graph)
    page, action, fields = _agenda_arrival(setup, surface)
    with runtime_role():
        shown = client.get(page)
        missing = client.post(action, fields)
        # A room is no desk, and an unknown place answers like an unknown visit.
        wrong = client.post(action, {**fields, "location_id": str(setup.room.pk)})
        unknown = client.post(action, {**fields, "location_id": str(uuid4())})
    assert f'<option value="{second.pk}">Upstairs desk</option>' in shown.text
    if surface != "grid":
        # A live redraw keeps the choice, and only for this visit.
        kept = f'<select id="agenda-location-{setup.appointment.pk}"'
        assert shown.text.count(kept) == 1
        assert 'hx-preserve="true"' in shown.text.split(kept)[1].split(">")[0]
    assert [missing.status_code, wrong.status_code, unknown.status_code] == [
        409,
        404,
        404,
    ]
    with owner_context(booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "scheduled"
        assert not AppointmentTransition.objects.filter(to_status="arrived").exists()
        assert not QueueEntry.objects.exists()
    with runtime_role():
        chosen = client.post(action, {**fields, "location_id": str(second.pk)})
        receipt = client.get(chosen["Location"])
    assert chosen.status_code == 303
    said = f"Synthetic Booking Persona · Upstairs desk · {gettext('Arrival recorded.')}"
    assert said.removesuffix(".") in receipt.text
    with owner_context(booking.organization_id):
        entry = QueueEntry.objects.get(appointment_id=setup.appointment.pk)
        assert entry.location_id == second.pk


@pytest.mark.parametrize("surface", ["day", "list"])
def test_a_desk_closed_meanwhile_is_not_an_ended_session(
    rbac_graph: RbacGraph, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        closed = create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Upstairs desk", kind="location"),
        )
    with owner_context(booking.organization_id):
        Resource.objects.filter(pk=closed.pk).update(active=False)
    client, _ = receptionist_client(rbac_graph)
    _, action, fields = _agenda_arrival(setup, surface)
    with runtime_role():
        refused = client.post(action, {**fields, "location_id": str(closed.pk)})
    assert refused.status_code == 409
    assert ReceptionConflictError().message in refused.text
    with owner_context(booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "scheduled"
        assert not QueueEntry.objects.exists()


@pytest.mark.parametrize("surface", ["day", "list"])
def test_a_forgotten_agenda_arrival_asks_no_desk_and_joins_no_queue(
    rbac_graph: RbacGraph, superuser_database_url: str, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Upstairs desk", kind="location"),
        )
    client, _ = receptionist_client(rbac_graph)
    page, action, fields = _agenda_arrival(setup, surface)
    next_day = datetime(2035, 6, 3, 12, tzinfo=UTC)
    with pinned_clock(superuser_database_url, next_day), runtime_role():
        shown = client.get(page)
        accepted = client.post(action, fields)
        receipt = client.get(accepted["Location"])
    assert f'id="agenda-arrive-{setup.appointment.pk}"' in shown.text
    assert b'name="location_id"' not in shown.content
    said = gettext("Arrival recorded.")
    assert f"Synthetic Booking Persona · {said}<" in receipt.text
    with owner_context(booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "arrived"
        assert not QueueEntry.objects.exists()


def test_board_uses_the_existing_day_and_practitioner_queries(
    rbac_graph: RbacGraph, django_assert_max_num_queries: DjangoAssertNumQueries
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        _arrive(setup)
        create_synthetic_appointment(
            setup.booking,
            start_local="2035-06-02T10:00",
            end_local="2035-06-02T11:00",
        )
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{setup.booking.clinic_id}/reception/"
    with runtime_role(), django_assert_max_num_queries(97):
        response = client.post(url, {"intent": "view", "day": "2035-06-02"})
    assert response.status_code == 200
    assert response.context["visit_count"] == 2
    assert response.context["waiting_count"] == 1
    assert response.content.count(b"data-work-start") == 1
    assert response.content.count(b'data-visit-state="scheduled"') == 1
    assert response.content.count(b'data-visit-state="arrived"') == 1
    assert b'type="hidden" name="location_id"' in response.content
    assert gettext("No issued payment pending").encode() not in response.content
    assert pgettext("visit state", "Late").encode() not in response.content


def test_the_next_action_moves_on_and_marks_where_work_starts(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        for hour in (10, 11):
            create_synthetic_appointment(
                setup.booking,
                start_local=f"2035-06-02T{hour}:00",
                end_local=f"2035-06-02T{hour + 1}:00",
            )
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{setup.booking.clinic_id}/reception/"
    view = {"intent": "view", "day": "2035-06-02"}
    with runtime_role():
        nobody_waits = client.post(url, view).content.decode()
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
    with runtime_role():
        one_waits = client.post(url, view).content.decode()
    for html, offers, start_class in (
        (nobody_waits, 3, "reception-arrival"),
        (one_waits, 2, "reception-queue-row reception-next"),
    ):
        buttons = _arrival_buttons(html)
        assert len(buttons) == offers
        filled = ["button--secondary" not in button for button in buttons]
        assert filled == [True, *[False] * (offers - 1)]
        assert re.findall(r'class="([^"]*)" data-work-start', html) == [start_class]
        assert html.count("data-work-start") == 1
        calls = re.findall(
            rf"(<button[^>]*>){re.escape(gettext('Call to room'))}</button>", html
        )
        assert all("button--secondary" in call for call in calls)
        # A link inside a form would hold live updates back while it has the focus.
        outside = re.sub(r"<form.*?</form>", "", html, flags=re.DOTALL)
        assert f'href="{url}">{gettext("Refresh")}' in outside
    ticket = one_waits.split("data-work-start")[1].split("</article>")[0]
    assert entry.ticket_code in ticket
    assert gettext("Call to room") in ticket


def test_the_next_caller_is_the_first_to_arrive_at_any_desk(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    clinic_id = setup.booking.clinic_id
    context = (setup.booking.actor_id, setup.booking.organization_id)
    with runtime_role(), tenant_context(*context):
        annex = create_resource(
            clinic_id=clinic_id, content=ResourceInput(name="Annex", kind="location")
        )
        second = create_synthetic_appointment(
            setup.booking, start_local="2035-06-02T10:00", end_local="2035-06-02T11:00"
        )
        # The queue is read desk by desk, so the first to arrive goes to the last one.
        low, high = sorted((setup.location, annex), key=lambda desk: desk.pk)
        first_entry, second_entry = (
            mark_arrived(
                clinic_id=clinic_id,
                appointment_id=visit.pk,
                location_id=desk.pk,
                expected_revision=visit.revision,
                command_id=uuid4(),
            )
            for visit, desk in ((setup.appointment, high), (second, low))
        )
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{clinic_id}/reception/"
    with runtime_role():
        waiting = client.get(url)
    assert [entry.pk for entry in waiting.context["queue"]] == [
        first_entry.pk,
        second_entry.pk,
    ]
    assert waiting.context["next_call"] == first_entry.pk
    rows = waiting.content.decode().split('<article class="reception-queue-row')[1:]
    assert ["reception-next" in row for row in rows] == [True, False]
    for row, entry, desk in zip(
        rows, (first_entry, second_entry), (high, low), strict=True
    ):
        assert entry.ticket_code in row
        assert desk.name in row
        assert f'name="queue_entry_id" value="{entry.pk}"' in row
    with runtime_role(), tenant_context(*context):
        call_to_room(
            clinic_id=clinic_id,
            queue_entry_id=first_entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=first_entry.revision,
        )
    with runtime_role():
        called = client.get(url)
    assert called.context["next_call"] == second_entry.pk
    past = called.content.decode().split('<article class="reception-queue-row')[2]
    assert first_entry.ticket_code in past
    assert gettext("Called") in past
    assert high.name in past


def test_older_calls_stay_on_the_page_behind_a_link(rbac_graph: RbacGraph) -> None:
    setup = _setup(rbac_graph)
    clinic_id = setup.booking.clinic_id
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{clinic_id}/reception/"
    calls: list[str] = []
    boards: list[str] = []
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        ward = create_resource(
            clinic_id=clinic_id,
            content=ResourceInput(name="Synthetic ward", kind="room", capacity=5),
        )
    for unit, start_at in enumerate(("08:00", "08:30", "10:00", "10:30", "11:00"), 1):
        hour, minute = start_at.split(":")
        end_at = f"{hour}:30" if minute == "00" else f"{int(hour) + 1:02d}:00"
        with (
            runtime_role(),
            tenant_context(setup.booking.actor_id, setup.booking.organization_id),
        ):
            visit = create_synthetic_appointment(
                setup.booking,
                start_local=f"2035-06-02T{start_at}",
                end_local=f"2035-06-02T{end_at}",
            )
            entry = mark_arrived(
                clinic_id=clinic_id,
                appointment_id=visit.pk,
                location_id=setup.location.pk,
                expected_revision=visit.revision,
                command_id=uuid4(),
            )
            call_to_room(
                clinic_id=clinic_id,
                queue_entry_id=entry.pk,
                room_id=ward.pk,
                room_unit=unit,
                expected_revision=entry.revision,
            )
        calls.append(entry.ticket_code)
        with runtime_role():
            boards.append(client.get(url).content.decode())
    third, last = boards[2], boards[-1]
    assert "older-open" not in third
    assert "reception-older" not in third
    assert re.findall(r'class="reception-ticket">([^<]+)<', last) == calls[::-1]
    rows = last.split('<article class="reception-queue-row')[1:]
    assert ["reception-older" in row for row in rows] == [False] * 3 + [True] * 2
    assert last.count('class="older-open"') == 1
    assert not re.search(r"<details[^>]*\sopen", last)


def test_an_active_delay_is_on_show_while_its_form_stays_closed(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{setup.booking.clinic_id}/reception/"
    with runtime_role():
        on_time = client.get(url).content.decode()
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        broadcast_clinician_delay(
            clinic_id=setup.booking.clinic_id,
            practitioner_id=setup.booking.practitioner_id,
            minutes=15,
            expected_revision=0,
        )
    with runtime_role():
        delayed = client.get(url).content.decode()
    assert "reception-delays" not in on_time
    outside = re.sub(r"<details.*?</details>", "", delayed, flags=re.DOTALL)
    on_show = outside.split('class="reception-delays"')[1].split("</section>")[0]
    minutes = gettext("%(name)s · %(minutes)s minutes") % {"name": "", "minutes": 15}
    assert minutes in on_show
    for html in (on_time, delayed):
        assert 'name="minutes"' in html
        # reception.js holds live updates back while any disclosure is open.
        assert not re.search(r"<details[^>]*\sopen", html)


@pytest.mark.parametrize("htmx", [False, True], ids=["page", "partial"])
def test_a_refusal_stands_outside_every_form(
    rbac_graph: RbacGraph, *, htmx: bool
) -> None:
    setup = _setup(rbac_graph)
    client, _ = receptionist_client(rbac_graph)
    with runtime_role():
        response = client.post(
            f"/scheduling/clinics/{setup.booking.clinic_id}/reception/",
            {
                "intent": "arrive",
                "appointment_id": str(setup.appointment.pk),
                "location_id": str(setup.location.pk),
                "command_id": str(uuid4()),
                "expected_revision": str(setup.appointment.revision + 1),
                "day": "2035-06-02",
            },
            headers={"HX-Request": "true"} if htmx else {},
        )
    assert response.status_code == 409
    html = response.content.decode()
    assert html.count("data-focus-error") == 1
    # A focused form counts as a form in use, which would hold live updates back.
    assert "data-focus-error" in re.sub(r"<form.*?</form>", "", html, flags=re.DOTALL)
    # A live update replaces the board; the page's refusal has to outlast it.
    board = html.split('id="reception-board"')[1]
    assert ("data-focus-error" in board) == htmx


def test_readiness_only_lists_exceptions_and_keeps_location_choices(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        create_resource(
            clinic_id=setup.booking.clinic_id,
            content=ResourceInput(name="Second desk", kind="location"),
        )
        screen = view_reception_day(
            clinic_id=setup.booking.clinic_id, day=setup.appointment.start_at.date()
        )
    (arrival,) = screen.arrivals

    def board(readiness: ArrivalReadiness, *, late: bool = False) -> str:
        row = replace(arrival, readiness=readiness, late=late)
        return render_to_string(
            "scheduling/partials/reception_board.html",
            {
                "screen": screen,
                "arrivals": [(row, "ana.silva", None)],
                "can_manage_reception": True,
                "visit_count": 1,
                "waiting_count": 0,
                "csrf_token": "synthetic",
            },
        )

    clear = board(ArrivalReadiness(0, 0, None, identity_document_recorded=True))
    assert "reception-readiness" not in clear
    assert gettext("Payment status unavailable for this role") not in clear
    assert "Ana Silva" in clear
    assert (
        '<select id="arrival-location-1" name="location_id" autocomplete="off">'
        in clear
    )
    assert "Second desk" in clear
    tasks = ArrivalReadiness(
        2, 1, payment_pending=True, identity_document_recorded=False
    )
    pending = board(tasks)
    assert gettext("Pending items:") in pending
    # Everything is pending, and the arrival can be registered all the same.
    (button,) = _arrival_buttons(pending)
    assert "disabled" not in button
    assert gettext("payment") in pending.split('class="reception-readiness"')[1]
    restricted = board(replace(tasks, payment_pending=None))
    assert gettext("payment") not in restricted.split('class="reception-readiness"')[1]
    late_word = pgettext("visit state", "Late")
    assert gettext("Scheduled") in clear
    assert late_word not in clear
    assert late_word in board(tasks, late=True)


def test_arrival_enqueues_once_and_server_computes_readiness(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    command = uuid4()
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup, command_id=command)
        replay = _arrive(setup, command_id=command)
        readiness = arrival_readiness(
            clinic_id=setup.booking.clinic_id, appointment_id=setup.appointment.pk
        )
        assert replay.pk == entry.pk
        assert QueueEntry.objects.filter(appointment=setup.appointment).count() == 1
        assert entry.position == 1
        assert entry.ticket_code == "A1"
        assert readiness.forms_pending == 0
        assert readiness.payment_pending is False
        assert readiness.identity_document_recorded is False


def _undo(setup: ReceptionSetup, entry: QueueEntry) -> None:
    undo_arrival(
        clinic_id=setup.booking.clinic_id,
        queue_entry_id=entry.pk,
        expected_revision=entry.revision,
    )


def test_old_undo_reports_the_current_call_without_changing_it(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        original = _arrive(setup)
        _undo(setup, original)
        setup.appointment.refresh_from_db()
        current = _arrive(setup)
        _race_command(setup, current, "call")
        current.refresh_from_db()
        setup.appointment.refresh_from_db()
        revision = setup.appointment.revision
        called_revision = current.revision
    with runtime_role():
        replay = client.post(
            f"/scheduling/clinics/{booking.clinic_id}/reception/",
            {
                "day": "2035-06-02",
                "intent": "undo",
                "queue_entry_id": original.pk,
                "expected_revision": original.revision,
            },
        )
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        setup.appointment.refresh_from_db()
        current.refresh_from_db()
        assert (setup.appointment.status, setup.appointment.revision) == (
            "arrived",
            revision,
        )
        assert (current.state, current.revision) == ("called", called_revision)
    assert replay.context["visit_count"] == 1
    assert replay.context["waiting_count"] == 0
    assert [ticket.pk for ticket in replay.context["queue"]] == [current.pk]
    assert current.ticket_code.encode() in replay.content
    assert "voltou a ficar agendada" not in replay.content.decode()
    assert replay.status_code == 409
    assert "Esta chegada já foi desfeita" in replay.content.decode()


def test_waiting_time_counts_only_the_uncorrected_arrival(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    manager, _ = permission_actor(rbac_graph, "clinic_manager")
    query = metric_query("waiting_time")
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        original = _arrive(setup)
        _undo(setup, original)
        setup.appointment.refresh_from_db()
        current = _arrive(setup)
        screen = view_reception_day(clinic_id=booking.clinic_id)
        assert [ticket.pk for ticket in screen.queue] == [current.pk]
    with runtime_role(), tenant_context(manager, booking.organization_id):
        waiting = refresh_metric(
            clinic_id=booking.clinic_id, query=query, command_id=uuid4()
        )
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        _race_command(setup, current, "call")
    with runtime_role(), tenant_context(manager, booking.organization_id):
        called = refresh_metric(
            clinic_id=booking.clinic_id, query=query, command_id=uuid4()
        )
    assert called.rows[0]["denominator"] == "1"
    assert (called.rows[0]["missing"], called.status) == ("0", "fresh")
    assert (waiting.rows[0]["missing"], waiting.status) == ("1", "partial")


def test_undo_preserves_history_and_rearrival_gets_a_fresh_ticket(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    command = uuid4()
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        first = _arrive(setup, command_id=command)
        _undo(setup, first)
        _undo(setup, first)
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "scheduled"
        assert setup.appointment.revision == 3
        assert not view_reception_day(clinic_id=booking.clinic_id).queue
        with pytest.raises(ReceptionConflictError):
            _arrive(setup, command_id=command)
        next_ticket = _arrive(setup)
        _undo(setup, first)
        assert next_ticket.ticket_code == "A2"
        assert next_ticket.pk != first.pk
        original = QueueEntry.objects.get(pk=first.pk)
        assert original.state == "withdrawn"
        assert original.created_at == first.created_at
        assert original.location_id == first.location_id
        assert original.ticket_code == first.ticket_code
        assert (
            setup.appointment.transitions.filter(
                from_status="arrived", to_status="scheduled"
            ).count()
            == 1
        )
        called = call_to_room(
            clinic_id=booking.clinic_id,
            queue_entry_id=next_ticket.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=next_ticket.revision,
        )
        assert called.state == "called"
        issued = issue_display_device(clinic_id=booking.clinic_id)
    with owner_context(booking.organization_id):
        assert (
            AuditEvent.objects.filter(
                event_type="scheduling.queue.progressed",
                affected_record_id=str(first.pk),
                payload__reason_code="arrival_undone",
            ).count()
            == 1
        )
    digest = hashlib.sha256(issued.token.encode("ascii")).hexdigest()
    with runtime_role(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT clinic_app.reception_display(%s)", [digest])
        tickets = json.loads(cursor.fetchone()[0])["tickets"]
        assert [item["ticket"] for item in tickets] == [next_ticket.ticket_code]


@pytest.mark.parametrize("block", ["encounter", "charge", "call"])
def test_undo_refuses_after_work_begins(
    rbac_graph: RbacGraph, block: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = _setup(rbac_graph)
    # The charge is made during the visit, on the visit's clock.
    charged_at = setup.appointment.start_at
    monkeypatch.setattr(
        Invoice._meta.get_field("created_at"), "_get_default", lambda: charged_at
    )
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        ticket = _arrive(setup)
        if block == "charge":
            create_invoice(
                clinic_id=booking.clinic_id,
                patient_id=booking.patient_id,
                appointment_id=setup.appointment.pk,
                amount_minor=12345,
                idempotency_key=uuid4(),
            )
        if block == "call":
            call_to_room(
                clinic_id=booking.clinic_id,
                queue_entry_id=ticket.pk,
                room_id=setup.room.pk,
                room_unit=1,
                expected_revision=ticket.revision,
            )
    if block == "encounter":
        with (
            runtime_role(),
            tenant_context(booking.practitioner_id, booking.organization_id),
        ):
            open_encounter(
                clinic_id=booking.clinic_id, appointment_id=setup.appointment.pk
            )
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        with pytest.raises(ReceptionConflictError) as refused:
            _undo(setup, ticket)
        if block == "call":
            assert "já foi chamado" in refused.value.message
        ticket.refresh_from_db()
        setup.appointment.refresh_from_db()
        assert ticket.state == ("called" if block == "call" else "waiting")
        assert setup.appointment.status == "arrived"


def test_undo_cannot_be_split_or_taken_by_queue_authority(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    nurse, _ = permission_actor(rbac_graph, "nurse")
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        ticket = _arrive(setup)
        with (
            pytest.raises(IntegrityError, match="illegal queue transition"),
            transaction.atomic(),
        ):
            QueueEntry.objects.filter(pk=ticket.pk).update(state="withdrawn")
    with runtime_role(), tenant_context(nurse, booking.organization_id):
        with pytest.raises(ReceptionAccessDeniedError):
            _undo(setup, ticket)
        with (
            pytest.raises(DatabaseError, match="scheduling access denied"),
            transaction.atomic(),
        ):
            Appointment.objects.filter(pk=setup.appointment.pk).update(
                status="scheduled", last_command_id=uuid4()
            )
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        ticket.refresh_from_db()
        setup.appointment.refresh_from_db()
        assert (ticket.state, setup.appointment.status) == ("waiting", "arrived")


def _race_command(setup: ReceptionSetup, ticket: QueueEntry, action: str) -> None:
    clinic = setup.booking.clinic_id
    if action == "undo":
        _undo(setup, ticket)
    elif action == "call":
        call_to_room(
            clinic_id=clinic,
            queue_entry_id=ticket.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=ticket.revision,
        )
    elif action == "start":
        start(
            clinic_id=clinic,
            appointment_id=setup.appointment.pk,
            expected_revision=2,
            command_id=uuid4(),
        )
    else:
        mark_arrived(
            clinic_id=clinic,
            appointment_id=setup.appointment.pk,
            location_id=setup.location.pk,
            expected_revision=3 if action == "arrival" else 2,
            command_id=uuid4(),
        )


@pytest.mark.parametrize(
    ("first", "second", "status", "active"),
    [
        ("undo", "call", "scheduled", []),
        ("call", "undo", "arrived", ["called"]),
        ("undo", "start", "scheduled", []),
        ("start", "undo", "in_progress", ["in_room"]),
        ("undo", "arrival", "arrived", ["waiting"]),
        ("register_again", "undo", "scheduled", []),
    ],
)
def test_undo_serializes_with_other_desk(
    rbac_graph: RbacGraph, first: str, second: str, status: str, active: list[str]
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        ticket = _arrive(setup)
    changed = Event()
    contending = Event()

    def command(action: str, *, leader: bool) -> str:
        actor = booking.practitioner_id if action == "start" else booking.actor_id
        try:
            with runtime_role(), tenant_context(actor, booking.organization_id):
                if not leader:
                    assert changed.wait(timeout=20)
                    contending.set()
                _race_command(setup, ticket, action)
                if leader:
                    changed.set()
                    assert contending.wait(timeout=20)
        except (ReceptionConflictError, AppointmentLifecycleError):
            return "refused"
        finally:
            connections.close_all()
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(command, first, leader=True)
        right = pool.submit(command, second, leader=False)
        assert left.result() == "ok"
        replay = second == "arrival" or first == "register_again"
        assert right.result() == ("ok" if replay else "refused")
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == status
        screen = view_reception_day(clinic_id=booking.clinic_id)
        assert [row.state for row in screen.queue] == active


def test_a_ticket_without_a_room_stays_visible_but_cannot_be_called(
    rbac_graph: RbacGraph,
) -> None:
    booking = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        appointment = create_synthetic_appointment(booking)
        location = create_resource(
            clinic_id=booking.clinic_id,
            content=ResourceInput(name="Solo desk", kind="location"),
        )
        entry = mark_arrived(
            clinic_id=booking.clinic_id,
            appointment_id=appointment.pk,
            location_id=location.pk,
            expected_revision=appointment.revision,
            command_id=uuid4(),
        )
    client, _ = receptionist_client(rbac_graph)
    with runtime_role():
        response = client.get(
            f"/scheduling/clinics/{booking.clinic_id}/reception/",
            headers={"HX-Request": "true"},
        )
    assert response.status_code == 200
    assert response.context["first_call"] is None
    assert response.context["waiting_count"] == 1
    assert entry.ticket_code.encode() in response.content
    assert gettext("No active room configured.").encode() in response.content
    assert b"disabled>" + gettext("Call to room").encode() in response.content
    assert response.content.count(b"data-work-start") == 1


def test_nurse_calls_arrived_ticket_without_gaining_appointment_moves(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    nurse, _ = permission_actor(rbac_graph, "nurse")
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
    with runtime_role(), tenant_context(nurse, setup.booking.organization_id):
        with pytest.raises(CurrentActorError):
            require_permission("appointment.move", clinic_id=setup.booking.clinic_id)
        with pytest.raises(ReceptionAccessDeniedError):
            issue_display_device(clinic_id=setup.booking.clinic_id)
        called = call_to_room(
            clinic_id=setup.booking.clinic_id,
            queue_entry_id=entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=entry.revision,
        )
        assert called.state == "called"
        assert called.called_at is not None
        with pytest.raises(ReceptionConflictError):
            update_room_status(
                clinic_id=setup.booking.clinic_id,
                room_id=setup.room.pk,
                unit=1,
                state="cleaning",
                expected_revision=0,
            )
    with owner_context(setup.booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "arrived"


def test_readiness_counts_real_pending_work_without_blocking_arrival(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    administrator, _ = permission_actor(rbac_graph, "clinic_admin")
    with runtime_role(), tenant_context(administrator, setup.booking.organization_id):
        template = publish_template(
            clinic_id=setup.booking.clinic_id,
            key="reception-readiness",
            title="Synthetic readiness",
            questions=[
                {
                    "id": "q_prepared",
                    "label": "Synthetic question",
                    "type": "boolean",
                    "required": True,
                    "max_length": 5,
                    "options": [],
                }
            ],
        )
        for _ in range(2):
            publish_text(
                clinic_id=setup.booking.clinic_id,
                purpose="consultation_recording",
                text="Synthetic optional recording permission.",
            )
    with (
        runtime_role(),
        tenant_context(setup.booking.practitioner_id, setup.booking.organization_id),
    ):
        assign_for_appointment(
            clinic_id=setup.booking.clinic_id,
            appointment_id=setup.appointment.pk,
            template_id=template.pk,
        )
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        invoice = create_invoice(
            clinic_id=setup.booking.clinic_id,
            patient_id=setup.booking.patient_id,
            appointment_id=setup.appointment.pk,
            amount_minor=12345,
            idempotency_key=uuid4(),
        )
        issue_invoice(
            clinic_id=setup.booking.clinic_id,
            invoice_id=invoice.pk,
            expected_revision=invoice.revision,
        )
        readiness = arrival_readiness(
            clinic_id=setup.booking.clinic_id, appointment_id=setup.appointment.pk
        )
        assert readiness.forms_pending == 1
        assert readiness.consents_pending == 1
        assert readiness.payment_pending is True
        assert _arrive(setup).state == "waiting"
    nurse, _ = permission_actor(rbac_graph, "nurse")
    with (
        runtime_role(),
        tenant_context(nurse, setup.booking.organization_id),
        pytest.raises(ReceptionAccessDeniedError),
    ):
        arrival_readiness(
            clinic_id=setup.booking.clinic_id, appointment_id=setup.appointment.pk
        )


def test_delay_broadcast_has_revision_and_role_boundaries(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        delay = broadcast_clinician_delay(
            clinic_id=setup.booking.clinic_id,
            practitioner_id=setup.booking.practitioner_id,
            minutes=15,
            expected_revision=0,
        )
        screen = view_reception_day(clinic_id=setup.booking.clinic_id)
        assert [(row.pk, row.minutes) for row in screen.delays] == [(delay.pk, 15)]
        with pytest.raises(ReceptionConflictError):
            broadcast_clinician_delay(
                clinic_id=setup.booking.clinic_id,
                practitioner_id=setup.booking.practitioner_id,
                minutes=20,
                expected_revision=0,
            )
        with pytest.raises(ReceptionInputError):
            broadcast_clinician_delay(
                clinic_id=setup.booking.clinic_id,
                practitioner_id=setup.booking.practitioner_id,
                minutes=721,
                expected_revision=delay.revision,
            )
    nurse, _ = permission_actor(rbac_graph, "nurse")
    with (
        runtime_role(),
        tenant_context(nurse, setup.booking.organization_id),
        pytest.raises(ReceptionAccessDeniedError),
    ):
        broadcast_clinician_delay(
            clinic_id=setup.booking.clinic_id,
            practitioner_id=setup.booking.practitioner_id,
            minutes=20,
            expected_revision=delay.revision,
        )


def test_nurse_cannot_register_arrival_for_known_or_unknown_appointment(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    nurse, _ = permission_actor(rbac_graph, "nurse")
    with runtime_role(), tenant_context(nurse, setup.booking.organization_id):
        for appointment_id in (setup.appointment.pk, uuid4()):
            with pytest.raises(ReceptionAccessDeniedError):
                mark_arrived(
                    clinic_id=setup.booking.clinic_id,
                    appointment_id=appointment_id,
                    location_id=setup.location.pk,
                    expected_revision=1,
                    command_id=uuid4(),
                )
            for location_id in (None, setup.location.pk):
                with pytest.raises(ReceptionAccessDeniedError):
                    register_arrival(
                        clinic_id=setup.booking.clinic_id,
                        appointment_id=appointment_id,
                        location_id=location_id,
                        expected_revision=1,
                        command_id=uuid4(),
                    )
    with owner_context(setup.booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "scheduled"
        assert not QueueEntry.objects.exists()


def test_clinician_progress_updates_queue_in_the_same_transaction(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
        call_to_room(
            clinic_id=setup.booking.clinic_id,
            queue_entry_id=entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=entry.revision,
        )
    with (
        runtime_role(),
        tenant_context(setup.booking.practitioner_id, setup.booking.organization_id),
    ):
        setup.appointment.refresh_from_db()
        active = start(
            clinic_id=setup.booking.clinic_id,
            appointment_id=setup.appointment.pk,
            expected_revision=setup.appointment.revision,
            command_id=uuid4(),
        )
        entry.refresh_from_db()
        assert entry.state == "in_room"
        complete(
            clinic_id=setup.booking.clinic_id,
            appointment_id=active.pk,
            expected_revision=active.revision,
            command_id=uuid4(),
        )
        entry.refresh_from_db()
        assert entry.state == "done"


@pytest.mark.parametrize("surface", ["agenda", "reception"])
def test_no_show_obeys_the_deadline_and_replays_once(
    rbac_graph: RbacGraph, superuser_database_url: str, surface: str
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    client, _ = receptionist_client(rbac_graph)
    root = f"/scheduling/clinics/{booking.clinic_id}"
    if surface == "agenda":
        url = f"{root}/appointments/lifecycle/"
        fields = {"action": "mark_no_show"}
        status = 303
    else:
        url = f"{root}/reception/"
        fields = {"intent": "no_show", "day": "2035-06-02"}
        status = 200
    fields.update(
        appointment_id=str(setup.appointment.pk),
        expected_revision=str(setup.appointment.revision),
        command_id=str(uuid4()),
    )
    with runtime_role():
        assert client.post(url, fields).status_code == 409
    with (
        pinned_clock(superuser_database_url, setup.appointment.start_at),
        runtime_role(),
    ):
        assert client.post(url, fields).status_code == status
        assert client.post(url, fields).status_code == status
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        setup.appointment.refresh_from_db()
        assert setup.appointment.status == "no_show"
        assert setup.appointment.revision == 2


def test_today_two_tabs_progress_once_and_release_the_called_unit(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    clinic = booking.clinic_id
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        entry = _arrive(setup)
        call_to_room(
            clinic_id=clinic,
            queue_entry_id=entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=entry.revision,
        )
        with pytest.raises(ClinicalAccessDeniedError):
            start_visit(clinic_id=clinic, appointment_id=setup.appointment.pk)
    barrier = Barrier(2, timeout=20)

    def post(encounter_id: UUID | None) -> UUID:
        try:
            with (
                runtime_role(),
                tenant_context(booking.practitioner_id, booking.organization_id),
            ):
                barrier.wait()
                if encounter_id is None:
                    return start_visit(
                        clinic_id=clinic, appointment_id=setup.appointment.pk
                    ).pk
                encounter = Encounter.objects.get(pk=encounter_id)
                assert end_visit(clinic_id=clinic, encounter=encounter)
                return encounter_id
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(post, (None, None))
        assert first == second
        with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
            entry.refresh_from_db()
            assert entry.state == "in_room"
        assert list(pool.map(post, (first, second))) == [first, first]
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        entry.refresh_from_db()
        setup.appointment.refresh_from_db()
        assert entry.state == "done"
        assert entry.revision == 4
        assert setup.appointment.status == "completed"
        assert setup.appointment.revision == 4
        assert view_reception_day(clinic_id=clinic).rooms[0].state == "available"


@pytest.mark.usefixtures("resource_clock")
@pytest.mark.parametrize("retired", [False, True])
def test_the_ticket_offers_only_the_reserved_room_and_explains_a_mismatch(
    rbac_graph: RbacGraph,
    *,
    retired: bool,
) -> None:
    setup = _setup(rbac_graph)
    booking = setup.booking
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        catalog = _catalog(booking)
        reserved = catalog[0]
        appointment = book(booking, catalog, start="10:30")
        ticket = _arrive(replace(setup, appointment=appointment))
        if retired:
            retire_definition(
                clinic_id=booking.clinic_id, kind="resource", record_id=reserved.pk
            )
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{booking.clinic_id}/reception/"
    payload = {
        "intent": "call",
        "day": "2035-06-02",
        "queue_entry_id": str(ticket.pk),
        "room_id": str(setup.room.pk),
        "unit": "1",
        "expected_revision": str(ticket.revision),
    }
    if retired:
        with runtime_role():
            board = client.post(url, {"intent": "view", "day": "2035-06-02"})
        assert board.status_code == 200
        assert gettext("Room unavailable").encode() in board.content
        assert gettext("Call to room").encode() not in board.content
        assert gettext("Undo arrival").encode() in board.content
        # A desk that opened the page earlier still has the old button.
        condition = {
            "intent": "room",
            "day": "2035-06-02",
            "room_id": str(reserved.pk),
            "unit": "1",
            "state": "cleaning",
            "expected_revision": "0",
        }
        with runtime_role():
            late = client.post(url, {**payload, "room_id": str(reserved.pk)})
            assert client.post(url, condition).status_code == 409
            unknown = client.post(
                url,
                {
                    **payload,
                    "room_id": str(reserved.pk),
                    "queue_entry_id": str(uuid4()),
                },
            )
        assert late.status_code == 409
        assert "data-focus-error" in late.content.decode()
        summary = late.content.decode().split("data-focus-error")[1].split("</div>")[0]
        assert gettext("Room unavailable") in summary
        assert unknown.status_code == 404
        return
    with runtime_role():
        refused = client.post(url, payload)
        accepted = client.post(url, {**payload, "room_id": str(reserved.pk)})
    assert refused.status_code == 409
    reason = gettext("This visit is booked in %(room)s.") % {"room": reserved.name}
    assert reason.encode() in refused.content
    options = (
        refused.content.decode().split('name="room_id" required')[1].split(">", 1)[1]
    )
    assert options.split("</select>")[0].strip() == (
        f'<option value="{reserved.pk}" selected>{reserved.name}</option>'
    )
    assert 'type="hidden" name="unit" value="1"' in options.split("</form>")[0]
    assert accepted.status_code == 200
    with runtime_role(), tenant_context(booking.actor_id, booking.organization_id):
        ticket.refresh_from_db()
        assert ticket.room_id == reserved.pk


def test_public_projection_requires_live_token_and_contains_only_codes(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
        call_to_room(
            clinic_id=setup.booking.clinic_id,
            queue_entry_id=entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=entry.revision,
        )
        issued = issue_display_device(clinic_id=setup.booking.clinic_id)
    digest = hashlib.sha256(issued.token.encode("ascii")).hexdigest()
    with runtime_role(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT clinic_app.reception_display(%s)", [digest])
        projection = json.loads(cursor.fetchone()[0])
        assert set(projection) == {"tickets"}
        assert len(projection["tickets"]) == 1
        ticket = projection["tickets"][0]
        assert set(ticket) == {"ticket", "room", "state"}
        assert ticket["ticket"] == entry.ticket_code
        assert ticket["room"].startswith("R")
        assert "Synthetic" not in str(projection)
        cursor.execute("SELECT clinic_app.reception_display(%s)", ["0" * 64])
        assert cursor.fetchone() == (None,)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        revoke_display_device(
            clinic_id=setup.booking.clinic_id, device_id=issued.device_id
        )
    with runtime_role(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT clinic_app.reception_display(%s)", [digest])
        assert cursor.fetchone() == (None,)


def test_unknown_and_foreign_queue_selectors_are_indistinguishable(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
        for clinic, selector in (
            (setup.booking.clinic_id, uuid4()),
            (rbac_graph.clinic_b, entry.pk),
        ):
            with pytest.raises(ReceptionAccessDeniedError):
                call_to_room(
                    clinic_id=clinic,
                    queue_entry_id=selector,
                    room_id=setup.room.pk,
                    room_unit=1,
                    expected_revision=entry.revision,
                )
        entry.refresh_from_db()
        assert entry.state == "waiting"
        assert entry.revision == 1


def test_display_refusals_ignore_staff_cookie_and_revocation_is_immediate(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    staff, _ = receptionist_client(rbac_graph)
    anonymous = Client()
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        issued = issue_display_device(clinic_id=setup.booking.clinic_id)
    with runtime_role():
        absent = anonymous.get("/waiting-display/")
        forged = anonymous.get(
            "/waiting-display/", HTTP_AUTHORIZATION="Bearer " + "x" * 43
        )
        with_staff_cookie = staff.get(
            "/waiting-display/", HTTP_AUTHORIZATION="Bearer " + "x" * 43
        )
        active = anonymous.get(
            "/waiting-display/", HTTP_AUTHORIZATION="Bearer " + issued.token
        )
    assert active.status_code == 200
    assert set(active["Cache-Control"].split(", ")) == {
        "no-store",
        "private",
        "no-cache",
        "must-revalidate",
    }
    assert {
        response.status_code
        for response in (
            absent,
            forged,
            with_staff_cookie,
        )
    } == {403}
    assert absent.content == forged.content == with_staff_cookie.content
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        revoke_display_device(
            clinic_id=setup.booking.clinic_id, device_id=issued.device_id
        )
    with runtime_role():
        revoked = anonymous.get(
            "/waiting-display/", HTTP_AUTHORIZATION="Bearer " + issued.token
        )
    assert revoked.status_code == 403
    assert revoked.content == absent.content
    assert gettext("Device disconnected").encode() in revoked.content


def test_every_reception_table_hides_rows_from_another_tenant(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        entry = _arrive(setup)
        call_to_room(
            clinic_id=setup.booking.clinic_id,
            queue_entry_id=entry.pk,
            room_id=setup.room.pk,
            room_unit=1,
            expected_revision=entry.revision,
        )
        delay = broadcast_clinician_delay(
            clinic_id=setup.booking.clinic_id,
            practitioner_id=setup.booking.practitioner_id,
            minutes=10,
            expected_revision=0,
        )
        room = RoomStatus.objects.get(room_id=setup.room.pk, unit=1)
        device = issue_display_device(clinic_id=setup.booking.clinic_id)
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_b),
    ):
        assert not QueueEntry.objects.filter(pk=entry.pk).exists()
        assert not RoomStatus.objects.filter(pk=room.pk).exists()
        assert not ClinicianDelay.objects.filter(pk=delay.pk).exists()
        assert not DisplayDevice.objects.filter(pk=device.device_id).exists()
        assert (
            DisplayDevice.objects.filter(pk=device.device_id).update(active=False) == 0
        )
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        assert DisplayDevice.objects.get(pk=device.device_id).active is True


def test_two_calls_for_one_room_have_exactly_one_winner(
    rbac_graph: RbacGraph,
) -> None:
    setup = _setup(rbac_graph)
    with (
        runtime_role(),
        tenant_context(setup.booking.actor_id, setup.booking.organization_id),
    ):
        first = _arrive(setup)
        second_appointment = create_synthetic_appointment(
            setup.booking,
            start_local="2035-06-02T10:00",
            end_local="2035-06-02T11:00",
        )
        second = mark_arrived(
            clinic_id=setup.booking.clinic_id,
            appointment_id=second_appointment.pk,
            location_id=setup.location.pk,
            expected_revision=second_appointment.revision,
            command_id=uuid4(),
        )
    barrier = Barrier(2, timeout=20)

    def call(entry: QueueEntry) -> str:
        connections.close_all()
        try:
            with (
                runtime_role(),
                tenant_context(setup.booking.actor_id, setup.booking.organization_id),
            ):
                barrier.wait()
                try:
                    call_to_room(
                        clinic_id=setup.booking.clinic_id,
                        queue_entry_id=entry.pk,
                        room_id=setup.room.pk,
                        room_unit=1,
                        expected_revision=entry.revision,
                    )
                except ReceptionConflictError as error:
                    return error.message
                return "called"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(call, (first, second)))
    occupied = gettext("%(room)s is occupied.") % {"room": setup.room.name}
    assert sorted(outcomes) == sorted(["called", occupied])
