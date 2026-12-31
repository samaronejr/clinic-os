"""Logins that read as names are printed as names; every other value is untouched."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from apps.core.person_labels import person_label, person_signature
from apps.identity.models import User, UserClinicRole
from apps.scheduling.agenda_board import BoardLane
from apps.scheduling.availability_presenter import (
    AvailabilityRow,
    grouped_availability,
)
from django.template import Context, Template
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext

from billing.journal_support import FinanceSetup, finance_setup
from identity.permission_support import owner_context
from otp_test_support import runtime_role
from patient_http_support import receptionist_client
from renewal.test_billing_views import staff_client
from scheduling.appointment_http_support import (
    appointment_create_url,
    prepare_payload,
    seed_enrollment,
)
from scheduling.availability_http_support import (
    ADJACENT,
    MORNING,
    active_block_ids,
    availability_list_url,
    create_form_payload,
    grant_role,
    seed_block,
)

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

__all__ = ("finance_setup",)

LOGIN = "helena.prado"
SIGNATURE = "Helena Prado (helena.prado)"
UNCHANGED = (
    "drhelena",
    "rbac-physician-1",
    "synthetic-practitioner-a",
    "helena.prado2",
    "Helena.Prado",
    "helena..prado",
    ".helena.prado",
    "helena.prado\n",
    "joão.silva",
    "helena.prado@clinic.invalid",
    "",
)


@pytest.mark.parametrize(
    ("login", "name"),
    [
        (LOGIN, "Helena Prado"),
        ("joao.da.silva", "Joao da Silva"),
        ("maria_souza", "Maria Souza"),
        ("ana.de.do.das.dos.e.lima", "Ana de do das dos e Lima"),
        ("da.silva", "Da Silva"),
    ],
)
def test_a_login_made_of_words_reads_as_a_name(login: str, name: str) -> None:
    assert person_label(login) == name
    assert person_signature(login) == f"{name} ({login})"


@pytest.mark.parametrize("value", UNCHANGED)
def test_any_other_value_is_returned_unchanged(value: str) -> None:
    assert person_label(value) == value
    assert person_signature(value) == value


def test_a_missing_label_stays_missing() -> None:
    assert person_label(None) is None
    assert person_signature(None) is None


def test_filters_leave_markup_to_the_template_escaping() -> None:
    template = Template(
        "{% load workspace %}{{ name|person_label }}{{ name|person_signature }}"
    )

    assert template.render(Context({"name": "<b>a.b</b>"})) == (
        "&lt;b&gt;a.b&lt;/b&gt;" * 2
    )


@pytest.mark.parametrize(
    ("kind", "label", "printed"),
    [
        ("practitioner", LOGIN, "Helena Prado"),
        ("room", "sala.azul", "sala.azul"),
        ("room", "A & B", "A &amp; B"),
    ],
)
def test_the_board_names_professionals_and_keeps_room_names(
    kind: str, label: str, printed: str
) -> None:
    lane = BoardLane(kind, uuid4(), label)
    template = "scheduling/partials/agenda_board_grid.html"
    cell = {"kind": "free", "lane": lane, "day": "2035-06-04"}
    row = {"time": "08:00", "cells": [cell]}

    day = render_to_string(
        template, {"board": {"view": "day", "lanes": [lane]}, "rows": [row]}
    )
    week = render_to_string(
        template,
        {"board": {"view": "week", "lanes": [lane], "subject": lane}, "rows": [row]},
    )

    assert f'role="columnheader"><span>{printed}<' in day
    assert f"08:00, {printed}</span>" in day
    assert re.search(rf'id="agenda-grid-caption">{re.escape(printed)}:', week)
    assert "08:00, segunda, 4 de junho" in week


def _assessment() -> SimpleNamespace:
    return SimpleNamespace(author_label=LOGIN, get_state_display="", revision=1)


@pytest.mark.parametrize(
    ("template", "context", "lines"),
    [
        (
            "ehr/history.html",
            {
                "encounter": {
                    "clinic": {"timezone": "America/Sao_Paulo"},
                    "pk": uuid4(),
                },
                "sections": [
                    {
                        "entries": [{"assessment": _assessment()}],
                        "versions": [{"assessment": _assessment()}],
                        "assessments": [_assessment()],
                    }
                ],
            },
            3,
        ),
        ("retention/patient_records.html", {"records": [{"author_label": LOGIN}]}, 1),
        (
            "intake/patient_demographics.html",
            {"corrections": [{"record": {"actor_label": LOGIN}}]},
            1,
        ),
        (
            "intake/patient_contacts.html",
            {"overview": {}, "history_rows": [{"actor_label": LOGIN}]},
            1,
        ),
        (
            "intake/patient_access_manage.html",
            {"overview": {}, "grant_rows": [{"issued_by_label": LOGIN}]},
            1,
        ),
        (
            "identity/patient_access_log.html",
            {"entries": [{"clinician": LOGIN, "timezone": "America/Sao_Paulo"}]},
            1,
        ),
        (
            "prescription/partials/context.html",
            {
                "subject": {
                    "issuer_name": LOGIN,
                    "clinic_timezone": "America/Sao_Paulo",
                }
            },
            1,
        ),
    ],
)
def test_authorship_lines_keep_the_login_beside_the_name(
    template: str, context: dict[str, object], lines: int
) -> None:
    html = render_to_string(template, {"clinic_id": uuid4(), **context})

    assert html.count(SIGNATURE) == lines
    assert html.count(LOGIN) == lines


def test_two_people_without_a_readable_name_keep_their_own_free_periods() -> None:
    rows = tuple(
        AvailabilityRow(
            availability_id=uuid4(),
            practitioner_id=uuid4(),
            practitioner_label=gettext("Professional"),
            start_local="2035-06-02T08:00",
            end_local="2035-06-02T12:00",
        )
        for _ in range(2)
    )

    assert [group.total for group in grouped_availability(rows)] == [1, 1]


def _rename(user_id: UUID, username: str) -> None:
    User.objects.filter(pk=user_id).update(username=username)


def _assert_offered(html: str, value: str) -> None:
    offered = re.findall(
        r'<option value="([^"]*)"[^>]*>\s*Helena Prado\s*</option>', html
    )
    assert set(offered) == {value}
    assert LOGIN not in html


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", ["availability-list", "waitlist", "resource-settings"])
def test_scheduling_selects_offer_names(rbac_graph: RbacGraph, name: str) -> None:
    _rename(rbac_graph.physician, LOGIN)
    client, _receptionist = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.get(
            reverse(f"scheduling:{name}", kwargs={"clinic_id": rbac_graph.clinic_a})
        )

    assert response.status_code == 200
    _assert_offered(response.content.decode(), str(rbac_graph.physician))


@pytest.mark.django_db(transaction=True)
def test_booking_offers_names(rbac_graph: RbacGraph) -> None:
    _rename(rbac_graph.physician, LOGIN)
    client, receptionist = receptionist_client(rbac_graph)
    seed_block(rbac_graph, receptionist.pk, rbac_graph.clinic_a, rbac_graph.physician)
    enrollment = seed_enrollment(rbac_graph, receptionist.pk, rbac_graph.clinic_a)

    with runtime_role():
        response = client.post(
            appointment_create_url(rbac_graph.clinic_a), prepare_payload(enrollment)
        )

    assert response.status_code == 200
    _assert_offered(response.content.decode(), str(rbac_graph.physician))


@pytest.mark.django_db(transaction=True)
def test_tasks_offer_names(rbac_graph: RbacGraph) -> None:
    _rename(rbac_graph.physician, LOGIN)
    grant_role(
        rbac_graph,
        rbac_graph.physician,
        rbac_graph.clinic_b,
        UserClinicRole.Role.PHYSICIAN,
    )
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.filter(organization_id=rbac_graph.organization_a).update(
            workflow_bundle_version=2
        )

    with staff_client(rbac_graph.clinic_admin) as client:
        response = client.get(
            reverse("workflows:tasks", kwargs={"clinic_id": rbac_graph.clinic_b})
        )

    assert response.status_code == 200
    _assert_offered(response.content.decode(), f"user:{rbac_graph.physician}")


@pytest.mark.django_db(transaction=True)
def test_finance_offers_names(finance_setup: FinanceSetup) -> None:
    physician = finance_setup.graph.physician
    _rename(physician, LOGIN)

    with staff_client(finance_setup.graph.clinic_admin) as client:
        response = client.get(
            reverse("billing:finance", kwargs={"clinic_id": finance_setup.clinic_id})
        )

    assert response.status_code == 200
    _assert_offered(response.content.decode(), str(physician))


@pytest.mark.django_db(transaction=True)
def test_two_logins_with_one_printed_name_stay_two_professionals(
    rbac_graph: RbacGraph,
) -> None:
    _rename(rbac_graph.physician, LOGIN)
    _rename(rbac_graph.clinic_admin, "helena_prado")
    grant_role(
        rbac_graph,
        rbac_graph.clinic_admin,
        rbac_graph.clinic_a,
        UserClinicRole.Role.PHYSICIAN,
    )
    client, receptionist = receptionist_client(rbac_graph)
    url = availability_list_url(rbac_graph.clinic_a)

    with runtime_role():
        for practitioner, window in (
            (rbac_graph.physician, MORNING),
            (rbac_graph.clinic_admin, ADJACENT),
        ):
            posted = client.post(url, create_form_payload(practitioner, window))
            assert posted.status_code in {302, 303}
        html = client.get(url).content.decode()

    assert len(active_block_ids(rbac_graph, receptionist.pk, rbac_graph.clinic_a)) == 2
    assert len(re.findall(r"<caption[^>]*>Helena Prado ", html)) == 2
    assert LOGIN not in html
    assert "helena_prado" not in html
