"""Read the same two visits through the desk, clinician and patient screens."""

from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.scheduling import (
    agenda_board,
    agenda_queries,
    appointment_view,
    patient_views,
    reception_queries,
)
from apps.scheduling.services import complete, start
from apps.tenancy.db import tenant_context
from apps.workflows import today
from django.utils import timezone
from django.utils.html import strip_tags

from patient_http_support import receptionist_client
from patient_service_support import runtime_role
from renewal.test_encounters import physician_client
from renewal.test_self_booking import URL, _client, _session
from scheduling.appointment_http_support import agenda_at_url, reschedule_url
from scheduling.appointment_service_support import (
    arrived_synthetic_appointment,
    create_synthetic_appointment,
    seed_appointment_setup,
)

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph


def _states(body: bytes) -> set[tuple[str, str, str]]:
    # The grid puts the tone on the slot, the other screens on the badge.
    return {
        (status, tone, strip_tags(label).strip())
        for tone, status, label in re.findall(
            r'visit-state--(\w+).*?data-visit-state="(\w+)">(.*?)</span>',
            body.decode(),
            re.DOTALL,
        )
    }


@pytest.mark.django_db(transaction=True)
def test_staff_see_a_late_start_but_the_patient_sees_the_booking(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    clinic = setup.clinic_id
    day = "2035-06-02"
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        earlier = arrived_synthetic_appointment(setup)
        booked = create_synthetic_appointment(
            setup, start_local=f"{day}T10:00", end_local=f"{day}T11:00"
        )
    with runtime_role(), tenant_context(setup.practitioner_id, setup.organization_id):
        for transition in (start, complete):
            earlier = transition(
                clinic_id=clinic,
                appointment_id=earlier.pk,
                expected_revision=earlier.revision,
                command_id=uuid4(),
            )

    desk, _ = receptionist_client(rbac_graph)
    patient = _client(_session(setup))
    instant = booked.start_at + timedelta(minutes=35)
    clock = SimpleNamespace(**vars(timezone))
    clock.now = lambda: instant
    for reader in (
        agenda_queries,
        agenda_board,
        appointment_view,
        patient_views,
    ):
        monkeypatch.setattr(reader, "timezone", clock)
    monkeypatch.setattr(today, "utc_now", lambda: instant)
    monkeypatch.setattr(reception_queries, "scheduling_now", lambda: instant)

    late = ("scheduled", "missed", "Atrasada")
    done = ("completed", "done", "Concluída")
    root = f"/scheduling/clinics/{clinic}"
    with runtime_role():
        for url, expected in (
            (f"{root}/reception/", {late}),
            (agenda_at_url(clinic, "day", day), {late, done}),
            (f"{root}/agenda/grid/{day}/", {late, done}),
            (f"{root}/agenda/board/list/{day}/", {late, done}),
            (reschedule_url(booked.pk), {late}),
        ):
            response = desk.get(url)
            assert response.status_code == 200, url
            assert _states(response.content) == expected, url
        portal = patient.get(URL)
        assert portal.status_code == 200
        assert _states(portal.content) == {("scheduled", "neutral", "Agendada"), done}
        assert b"Atrasada" not in portal.content
    with physician_client(rbac_graph) as physician:
        schedule = physician.get(f"/clinics/{clinic}/today/")
        assert schedule.status_code == 200
        assert _states(schedule.content) == {late, done}
