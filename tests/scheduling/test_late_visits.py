"""A late visit is worked out on read, by one rule, and never stored.

A visit is late while it is still ``scheduled`` after its start. The five read
models behind the staff screens ask ``Appointment.is_late`` and share one clock
reading per page. The JSON API keeps the stored state, and a patient reads it.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from itertools import chain, repeat
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final

import pytest
from apps.identity.templatetags.clinic_locale import visit_state
from apps.intake import portal
from apps.scheduling import (
    agenda_board,
    agenda_queries,
    appointment_view,
    patient_views,
    reception_queries,
)
from apps.scheduling.models import Appointment
from apps.scheduling.services import cancel_appointment
from apps.tenancy.db import tenant_context
from apps.workflows import today
from django.utils import timezone

from core.test_ui_api import _signed_in
from otp_test_support import OTP_RAW_CREDENTIAL, create_receptionist
from patient_service_support import runtime_role
from renewal.test_self_booking import _client, _session
from scheduling.appointment_service_support import (
    arrived_synthetic_appointment,
    create_synthetic_appointment,
    seed_appointment_setup,
)
from scheduling.lifecycle_world import pinned_clock
from scheduling.test_agenda_board import BOARD_API

if TYPE_CHECKING:
    from conftest import RbacGraph

DAY: Final = date(2035, 6, 2)
# 09:35 at the clinic, in America/Sao_Paulo.
NOW: Final = datetime(2035, 6, 2, 12, 35, tzinfo=UTC)
READ_MODELS: Final = (
    agenda_board,
    agenda_queries,
    appointment_view,
    today,
)


def _start_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the next page at 09:35; a second clock reading is an hour later."""
    for module in READ_MODELS:
        readings = chain([NOW], repeat(NOW + timedelta(hours=1)))
        clock = SimpleNamespace(**vars(timezone))
        clock.now = readings.__next__
        monkeypatch.setattr(module, "timezone", clock)


@pytest.mark.parametrize("status", Appointment.Status.values)
def test_only_a_scheduled_visit_past_its_start_is_late(status: str) -> None:
    visit = Appointment(status=status, start_at=NOW - timedelta(minutes=35))
    assert visit.is_late(NOW) is (status == "scheduled")
    visit.start_at = NOW
    assert not visit.is_late(NOW)


@pytest.mark.django_db(transaction=True)
def test_every_staff_read_model_finds_the_same_late_visit(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch, superuser_database_url: str
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    clinic = setup.clinic_id
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        received = arrived_synthetic_appointment(
            setup, start_local="2035-06-02T08:00", end_local="2035-06-02T08:30"
        ).pk
        cancelled = create_synthetic_appointment(
            setup, start_local="2035-06-02T08:30", end_local="2035-06-02T09:00"
        ).pk
        cancel_appointment(
            appointment_id=cancelled, reason=Appointment.CancellationReason.OTHER
        )
        late = create_synthetic_appointment(
            setup, start_local="2035-06-02T09:00", end_local="2035-06-02T09:30"
        ).pk
        coming = create_synthetic_appointment(
            setup, start_local="2035-06-02T10:00", end_local="2035-06-02T10:30"
        ).pk

        _start_page(monkeypatch)
        with pinned_clock(superuser_database_url, NOW):
            reception = reception_queries.view_reception_day(clinic_id=clinic, day=DAY)
        agenda = agenda_queries.view_agenda(
            clinic_id=clinic, view="day", date=DAY.isoformat()
        )
        boards = []
        for view in ("day", "week", "list"):
            _start_page(monkeypatch)
            boards.append(
                agenda_board.view_agenda_board(
                    clinic_id=clinic, view=view, date=DAY.isoformat()
                )
            )
        transitions = {}
        for visit in (received, cancelled, late, coming):
            _start_page(monkeypatch)
            page = appointment_view.view_appointment_for_transition(
                appointment_id=visit
            )
            transitions[visit] = page.late
    with runtime_role(), tenant_context(setup.practitioner_id, setup.organization_id):
        _start_page(monkeypatch)
        own_day = today.view_today(clinic_id=clinic)

    every = {received: False, cancelled: False, late: True, coming: False}
    # Reception and My day leave a cancelled visit out.
    open_visits = {received: False, late: True, coming: False}
    assert {row.appointment.pk: row.late for row in reception.arrivals} == open_visits
    assert reception.late_count == 1
    assert {row.appointment_id: row.late for row in own_day.appointments} == open_visits
    assert {row.appointment_id: row.late for row in agenda.items} == every
    for board in boards:
        shown = {row.appointment_id: row.late for row in board.appointments}
        assert shown == every, board.view
    assert transitions == every


@pytest.mark.django_db(transaction=True)
def test_the_api_keeps_the_stored_state_of_a_late_visit(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        create_synthetic_appointment(setup)
    receptionist = create_receptionist(rbac_graph)
    board = {"clinic_id": str(setup.clinic_id), "view": "list", "date": DAY.isoformat()}

    with runtime_role():
        api = _signed_in(receptionist.username, OTP_RAW_CREDENTIAL)
        _start_page(monkeypatch)
        answers = {
            "items": api.query(setup.clinic_id),
            "appointments": api.post(json.dumps(board), path=BOARD_API),
        }

    for rows, answer in answers.items():
        assert answer.status_code == 200, rows
        [visit] = json.loads(answer.content)[rows]
        assert visit["status"] == "scheduled"
        assert "late" not in visit


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("path", "minutes_after_start"),
    [
        pytest.param("/patient/appointments/", 35, id="appointments"),
        # The home names only a visit that is still to come.
        pytest.param("/patient/", -35, id="home"),
    ],
)
def test_a_patient_reads_the_stored_state(
    path: str,
    minutes_after_start: int,
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        visit = create_synthetic_appointment(setup)
    patient = _client(_session(setup))
    clock = SimpleNamespace(**vars(timezone))
    clock.now = lambda: visit.start_at + timedelta(minutes=minutes_after_start)
    for module in (patient_views, portal):
        monkeypatch.setattr(module, "timezone", clock)

    with runtime_role():
        page = patient.get(path)

    assert page.status_code == 200
    text = page.content.decode()
    assert visit_state("scheduled").word in text
    assert visit_state("scheduled", late=True).word not in text
