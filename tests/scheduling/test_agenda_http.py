from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

import pytest
from apps.identity.models import UserClinicRole
from apps.identity.templatetags.clinic_locale import day_words, visit_state
from apps.scheduling import agenda_queries
from apps.scheduling.agenda_presenter import clinic_local_today
from apps.scheduling.models import Appointment
from apps.scheduling.services import cancel_appointment
from apps.tenancy.db import tenant_context
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext

from accessible_document import Document
from auth.stepup_test_support import create_role_actor
from otp_test_support import runtime_role
from patient_http_support import (
    audit_event_types,
    patient_list_url,
    receptionist_client,
    relogin,
    verified_physician_client,
)
from scheduling.appointment_http_support import (
    AGENDA_VIEWED_EVENT,
    INSIDE_END,
    INSIDE_START,
    SYNTHETIC_PATIENT,
    BookingContext,
    agenda_at_url,
    agenda_url,
    appointment_create_url,
    cancel_url,
    create_payload,
    create_zone_clinic,
    local_time_markup,
    reschedule_url,
    seed_appointment,
    seed_enrollment,
)
from scheduling.availability_http_support import (
    FUTURE_DATE,
    LocalWindow,
    grant_role,
    seed_block,
)
from scheduling.test_resource_role_matrix import _verified_client

if TYPE_CHECKING:
    from django.test import Client

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

GAP_DATE: Final = "2031-03-09"
FOLD_DATE: Final = "2031-11-02"
SKIPPED_DATE: Final = "2011-12-30"
WEEK_MONDAY: Final = "2031-03-03"
WEEK_SUNDAY: Final = "2031-03-09"
NEXT_MONDAY: Final = "2031-03-10"
# Measured on the page before the toolbar was rebuilt.
LIST_QUERIES: Final = 55


def _clinic_with_one_appointment(graph: RbacGraph) -> tuple[Client, BookingContext]:
    client, receptionist = receptionist_client(graph)
    context = BookingContext(graph, receptionist.pk, graph.clinic_a)
    seed_block(graph, receptionist.pk, graph.clinic_a, graph.physician)
    enrollment_id = seed_enrollment(graph, receptionist.pk, graph.clinic_a)
    seed_appointment(context, enrollment_id, graph.physician)
    return client, context


def _part(body: bytes, pattern: str) -> str:
    """Return the one piece of markup that ``pattern`` captures."""
    [found] = re.findall(pattern, body.decode(), re.DOTALL)
    return str(found)


def _words(markup: str) -> str:
    return " ".join(strip_tags(markup).split())


def _links(markup: str) -> list[tuple[str, str]]:
    """Every link of a piece of markup, as (where it leads, what it says)."""
    return [
        (href, _words(label))
        for href, label in re.findall(
            r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', markup, re.DOTALL
        )
    ]


HEAD: Final = r'<header class="page-head agenda-head">(.*?)</header>'
EMPTY: Final = r'<div class="table-empty agenda-empty"[^>]*>(.*?)</div>\s*</div>'
STATE: Final = r'<td role="cell" class="agenda-state">(.*?)</td>'
ACTIONS: Final = r'<td role="cell" class="agenda-actions">(.*?)</td>'


def test_day_agenda_shows_the_local_range_and_the_state_only(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        response = client.get(agenda_at_url(context.clinic_id, "day", FUTURE_DATE))

    body = response.content
    assert response.status_code == 200
    assert SYNTHETIC_PATIENT.encode() in body
    assert local_time_markup(INSIDE_START) in body
    assert local_time_markup(INSIDE_END) in body
    # The clinic's own clock needs no introduction and no zone name.
    assert b"agenda-lede" not in body
    assert gettext("Brasília time").encode() not in body
    assert b"America/Sao_Paulo" not in body
    assert gettext("Scheduled").encode() in body
    assert b"1988-04-05" not in body
    assert audit_event_types(rbac_graph, context.actor).count(AGENDA_VIEWED_EVENT) == 1


def test_default_agenda_uses_the_clinic_local_civil_today(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        response = client.get(agenda_url(context.clinic_id))

    assert response.status_code == 200
    assert b'id="agenda-status"' in response.content
    today = clinic_local_today("America/Sao_Paulo")
    period = _part(response.content, r'<h2 class="[^"]*agenda-period[^>]*>(.*?)</h2>')
    assert f'<time datetime="{today}">{day_words(today)}</time>' in period
    assert _words(period) == f"{day_words(today)} {gettext('today')}"
    assert audit_event_types(rbac_graph, context.actor).count(AGENDA_VIEWED_EVENT) == 1


def test_week_agenda_uses_the_iso_week_civil_bounds(rbac_graph: RbacGraph) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        inside = client.get(agenda_at_url(context.clinic_id, "week", WEEK_SUNDAY))
        monday = client.get(agenda_at_url(context.clinic_id, "week", WEEK_MONDAY))
        outside = client.get(agenda_at_url(context.clinic_id, "week", NEXT_MONDAY))

    assert [inside.status_code, monday.status_code, outside.status_code] == [200] * 3
    assert SYNTHETIC_PATIENT.encode() in inside.content
    assert SYNTHETIC_PATIENT.encode() in monday.content
    assert SYNTHETIC_PATIENT.encode() not in outside.content


def test_daylight_gap_and_fold_days_carry_their_real_civil_bounds(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    clinic_id = create_zone_clinic(
        rbac_graph, receptionist.pk, rbac_graph.physician, "America/New_York"
    )
    relogin(client, receptionist.pk)
    context = BookingContext(rbac_graph, receptionist.pk, clinic_id)
    enrollment_id = seed_enrollment(rbac_graph, receptionist.pk, clinic_id)
    schedule = ((GAP_DATE, ("01:00", "01:45")), (FOLD_DATE, ("00:15", "00:45")))
    for day, window in schedule:
        seed_block(
            rbac_graph,
            receptionist.pk,
            clinic_id,
            rbac_graph.physician,
            LocalWindow(window[0], window[1], day),
        )
        seed_appointment(
            context,
            enrollment_id,
            rbac_graph.physician,
            (f"{day}T{window[0]}", f"{day}T{window[1]}"),
        )

    with runtime_role():
        gap = client.get(agenda_at_url(clinic_id, "day", GAP_DATE))
        fold = client.get(agenda_at_url(clinic_id, "day", FOLD_DATE))

    assert [gap.status_code, fold.status_code] == [200, 200]
    assert local_time_markup(f"{GAP_DATE}T01:00") in gap.content
    assert local_time_markup(f"{FOLD_DATE}T00:15") in fold.content
    assert local_time_markup(f"{FOLD_DATE}T00:15") not in gap.content


def test_a_nonexistent_local_minute_is_never_booked(rbac_graph: RbacGraph) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    clinic_id = create_zone_clinic(
        rbac_graph, receptionist.pk, rbac_graph.physician, "America/New_York"
    )
    relogin(client, receptionist.pk)
    enrollment_id = seed_enrollment(rbac_graph, receptionist.pk, clinic_id)

    with runtime_role():
        response = client.post(
            appointment_create_url(clinic_id),
            create_payload(
                enrollment_id,
                rbac_graph.physician,
                f"{GAP_DATE}T02:15",
                f"{GAP_DATE}T02:45",
            ),
        )

    assert response.status_code == 200
    assert b'id="booking-errors"' in response.content


def test_a_completely_skipped_civil_date_renders_an_empty_agenda(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    clinic_id = create_zone_clinic(
        rbac_graph, receptionist.pk, rbac_graph.physician, "Pacific/Apia"
    )
    relogin(client, receptionist.pk)

    with runtime_role():
        response = client.get(agenda_at_url(clinic_id, "day", SKIPPED_DATE))

    assert response.status_code == 200
    assert b"0 consulta neste dia." in response.content
    assert b'id="agenda-empty"' in response.content
    assert b'id="agenda-error"' not in response.content


@pytest.mark.parametrize(
    ("view", "day", "page"),
    [("month", FUTURE_DATE, 1), ("day", "2031-13-45", 1), ("day", FUTURE_DATE, 0)],
)
def test_malformed_agenda_input_renders_one_accessible_error(
    rbac_graph: RbacGraph,
    view: str,
    day: str,
    page: int,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        response = client.get(agenda_at_url(context.clinic_id, view, day, page))

    assert response.status_code == 200
    assert b'id="agenda-error"' in response.content
    assert SYNTHETIC_PATIENT.encode() not in response.content


@pytest.mark.usefixtures("ledger_day")
def test_physician_sees_only_own_rows_and_own_lifecycle_controls(
    rbac_graph: RbacGraph,
) -> None:
    _client, context = _clinic_with_one_appointment(rbac_graph)
    physician = verified_physician_client(rbac_graph)

    with runtime_role():
        response = physician.get(
            agenda_at_url(context.clinic_id, "day", FUTURE_DATE),
        )

    body = response.content
    assert response.status_code == 200
    assert SYNTHETIC_PATIENT.encode() in body
    # Own questionnaire action plus the arrival the services grant the booked
    # clinician (appointment.move_own); reception's links never render.
    actions = re.findall(rb'<button[^>]*name="action" value="([^"]+)"', body)
    assert set(actions) == {b"arrive", b"appointment"}
    assert b"/reschedule/" not in body
    assert b"/cancel/" not in body
    assert b"1988-04-05" not in body


def test_agenda_refuses_a_foreign_or_unknown_clinic(rbac_graph: RbacGraph) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    del context

    with runtime_role():
        foreign = client.get(agenda_url(rbac_graph.clinic_b))
        unknown = client.get(agenda_url(rbac_graph.organization_b))

    assert {foreign.status_code, unknown.status_code} == {404}


def test_agenda_responses_are_private_and_uncacheable(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        response = client.get(agenda_url(context.clinic_id))

    cache_control = response.headers["Cache-Control"]
    for directive in ("private", "no-store", "no-cache", "must-revalidate"):
        assert directive in cache_control
    assert "HX-Request" in response.headers["Vary"]


def test_agenda_paginates_without_any_query_string(rbac_graph: RbacGraph) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    context = BookingContext(rbac_graph, receptionist.pk, rbac_graph.clinic_a)
    seed_block(
        rbac_graph,
        receptionist.pk,
        rbac_graph.clinic_a,
        rbac_graph.physician,
        LocalWindow("08:00", "15:00"),
    )
    for index in range(26):
        enrollment_id = seed_enrollment(
            rbac_graph,
            receptionist.pk,
            rbac_graph.clinic_a,
            f"Patient {index:02d} Synthetic Testpatient",
            1 + index % 27,
        )
        start = f"{FUTURE_DATE}T{8 + index // 6:02d}:{(index % 6) * 10:02d}"
        end = f"{FUTURE_DATE}T{8 + index // 6:02d}:{(index % 6) * 10 + 5:02d}"
        seed_appointment(context, enrollment_id, rbac_graph.physician, (start, end))

    with runtime_role():
        first = client.get(agenda_at_url(rbac_graph.clinic_a, "day", FUTURE_DATE, 1))
        second = client.get(agenda_at_url(rbac_graph.clinic_a, "day", FUTURE_DATE, 2))

    assert [first.status_code, second.status_code] == [200, 200]
    assert "Página 1 de 2".encode() in first.content
    assert "Página 2 de 2".encode() in second.content
    assert agenda_at_url(rbac_graph.clinic_a, "day", FUTURE_DATE, 2).encode() in (
        first.content
    )
    assert b"?" not in first.content.split(b'class="agenda-pagination"')[1][:400]


def test_agenda_is_readable_by_a_second_clinic_manager_only_for_its_own_clinic(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    grant_role(
        rbac_graph,
        context.actor,
        rbac_graph.clinic_b,
        UserClinicRole.Role.RECEPTIONIST,
    )
    relogin(client, context.actor)

    with runtime_role():
        response = client.get(agenda_url(rbac_graph.clinic_b))

    assert response.status_code == 200
    assert SYNTHETIC_PATIENT.encode() not in response.content


def test_one_toolbar_names_the_day_first_and_books_from_it(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    clinic = context.clinic_id
    root = f"/scheduling/clinics/{clinic}/agenda"

    with runtime_role():
        day = client.get(agenda_at_url(clinic, "day", FUTURE_DATE))
        week = client.get(agenda_at_url(clinic, "week", FUTURE_DATE))

    head = _part(day.content, HEAD)
    assert _links(head) == [
        (f"{root}/day/2031-03-03/1/", gettext("Previous day")),
        (f"{root}/day/2031-03-05/1/", gettext("Next day")),
        (
            f"{root}/day/{clinic_local_today('America/Sao_Paulo')}/1/",
            gettext("Today"),
        ),
        (patient_list_url(clinic), gettext("Book appointment")),
        (f"{root}/day/{FUTURE_DATE}/1/", gettext("Day")),
        (f"{root}/week/{FUTURE_DATE}/1/", gettext("Week")),
        (f"{root}/board/month/{FUTURE_DATE}/", gettext("Month")),
        (f"{root}/grid/{FUTURE_DATE}/", gettext("Grid")),
    ]
    assert re.findall(r'<a class="button" href="([^"]+)"', head) == [
        patient_list_url(clinic)
    ]
    assert _words(head).startswith(gettext("Clinic agenda"))
    assert day_words(FUTURE_DATE) in head
    weekly = _part(week.content, HEAD)
    assert (f"{root}/board/week/{FUTURE_DATE}/", gettext("Grid")) in _links(weekly)
    # A week as a whole keeps its dates; each day of it is written in words.
    assert "03/03/2031" in weekly
    assert "09/03/2031" in weekly
    assert day_words(FUTURE_DATE) in _part(
        week.content, r'<tr class="agenda-day-row"[^>]*>(.*?)</tr>'
    )


def test_the_month_link_opens_the_month_board(rbac_graph: RbacGraph) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        page = client.get(agenda_at_url(context.clinic_id, "day", FUTURE_DATE))
        [month] = [
            href
            for href, label in _links(_part(page.content, HEAD))
            if label == gettext("Month")
        ]
        board = client.get(month)

    assert board.status_code == 200
    assert b'data-view="month"' in board.content


def test_a_visit_booked_35_minutes_ago_reads_late(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    url = agenda_at_url(context.clinic_id, "day", FUTURE_DATE)
    with runtime_role():
        before = client.get(url)

    start = datetime.fromisoformat(INSIDE_START).replace(
        tzinfo=ZoneInfo("America/Sao_Paulo")
    )
    clock = SimpleNamespace(**vars(timezone))
    clock.now = lambda: start + timedelta(minutes=35)
    monkeypatch.setattr(agenda_queries, "timezone", clock)
    with runtime_role():
        after = client.get(url)

    on_time, late = (_part(page.content, STATE) for page in (before, after))
    assert b'value="mark_no_show"' not in before.content
    assert after.content.count(b'value="mark_no_show"') == 1
    assert gettext("Mark no-show").encode() in after.content
    assert _words(on_time) == gettext("Scheduled")
    assert _words(late) == visit_state("scheduled", late=True).word == "Atrasada"
    # A word and a glyph, not only a colour.
    assert "visit-state--missed" in late
    assert '<svg class="icon"' in late


def test_a_physician_is_not_offered_booking_or_the_desk_links(
    rbac_graph: RbacGraph,
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    physician = verified_physician_client(rbac_graph)
    desk = [
        f"/scheduling/clinics/{context.clinic_id}/{page}/"
        for page in ("waitlist", "reminders")
    ]

    with runtime_role():
        url = agenda_at_url(context.clinic_id, "day", FUTURE_DATE)
        reception, own, nothing = (
            client.get(url),
            physician.get(url),
            physician.get(agenda_at_url(context.clinic_id, "day", NEXT_MONDAY)),
        )

    for page in (own, nothing):
        assert page.status_code == 200
        assert gettext("Book appointment").encode() not in page.content
        assert not any(link.encode() in page.content for link in desk)
    assert gettext("Book appointment").encode() in reception.content
    assert all(link.encode() in reception.content for link in desk)


def test_an_empty_day_offers_booking_and_nothing_else(rbac_graph: RbacGraph) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)

    with runtime_role():
        response = client.get(agenda_at_url(context.clinic_id, "day", NEXT_MONDAY))

    empty = _part(response.content, EMPTY)
    assert _links(empty) == [
        (patient_list_url(context.clinic_id), gettext("Book appointment"))
    ]
    assert "<button" not in empty


@pytest.mark.parametrize(
    ("role", "can_manage"),
    [
        (UserClinicRole.Role.RECEPTIONIST, True),
        (UserClinicRole.Role.CLINIC_ADMIN, True),
        (UserClinicRole.Role.OWNER, True),
        (UserClinicRole.Role.PHYSICIAN, False),
        (UserClinicRole.Role.SCHEDULER, False),
        (UserClinicRole.Role.CLINIC_MANAGER, False),
    ],
)
def test_a_refused_date_takes_the_focus_and_leads_back_to_today(
    rbac_graph: RbacGraph, role: UserClinicRole.Role, can_manage: bool
) -> None:
    reception, context = _clinic_with_one_appointment(rbac_graph)
    client = (
        reception
        if role == UserClinicRole.Role.RECEPTIONIST
        else _verified_client(create_role_actor(rbac_graph, role))
    )
    clinic = context.clinic_id
    with runtime_role():
        response = client.get(agenda_at_url(clinic, "week", "2026-02-30"))

    assert response.status_code == 200
    alert = Document(response.content).attributes_for("agenda-error")
    assert alert["role"] == "alert"
    assert alert["tabindex"] == "-1"
    assert "autofocus" in alert
    markup = _part(response.content, r'<div [^>]*id="agenda-error"[^>]*>(.*?)</div>')
    assert _links(markup) == [(agenda_url(clinic), gettext("Open today's agenda"))]
    shell = _part(
        response.content, r'<section [^>]*id="agenda-shell"[^>]*>(.*?)</section>'
    )
    assert 'id="agenda-error"' in shell
    for path, label in (
        ("waitlist", "Lista de espera"),
        ("reminders", "Lembretes de consulta"),
    ):
        href = f"/scheduling/clinics/{clinic}/{path}/"
        labels = [text for link, text in _links(shell) if link == href]
        assert labels == ([label] if can_manage else [])


@pytest.mark.usefixtures("ledger_day")
def test_a_row_says_nothing_where_nothing_can_be_done(rbac_graph: RbacGraph) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    context = BookingContext(rbac_graph, receptionist.pk, rbac_graph.clinic_a)
    seed_block(rbac_graph, receptionist.pk, context.clinic_id, rbac_graph.physician)
    enrollment_id = seed_enrollment(rbac_graph, receptionist.pk, context.clinic_id)
    visit = seed_appointment(context, enrollment_id, rbac_graph.physician)
    url = agenda_at_url(context.clinic_id, "day", FUTURE_DATE)

    with runtime_role():
        open_row = client.get(url)
        with tenant_context(receptionist.pk, rbac_graph.organization_a):
            cancel_appointment(
                appointment_id=visit.pk, reason=Appointment.CancellationReason.OTHER
            )
        closed_row = client.get(url)

    actions = _part(open_row.content, ACTIONS)
    assert [href for href, _ in _links(actions)] == [
        reschedule_url(visit.pk),
        cancel_url(visit.pk),
    ]
    # Both stay in sight as quiet links; the next step is the one outlined button.
    assert re.findall(r'class="button (button--\w+)"', actions) == [
        "button--quiet",
        "button--quiet",
        "button--secondary",
    ]
    assert not _words(_part(closed_row.content, ACTIONS))
    assert gettext("No action available").encode() not in closed_row.content
    assert _words(_part(closed_row.content, STATE)) == gettext("Cancelled")
    # A refresh puts the focus back by id, so each control of a row has its own.
    document = Document(open_row.content)
    document.assert_unique_identifiers()
    for control in ("reschedule", "cancel", "arrive"):
        assert document.attributes_for(f"agenda-{control}-{visit.pk}")


@pytest.mark.parametrize("view", ["day", "week"])
def test_the_list_asks_the_database_no_more_than_before(
    rbac_graph: RbacGraph, view: str
) -> None:
    client, context = _clinic_with_one_appointment(rbac_graph)
    url = agenda_at_url(context.clinic_id, view, FUTURE_DATE)

    with runtime_role():
        assert client.get(url).status_code == 200
        with CaptureQueriesContext(connection) as captured:
            assert client.get(url).status_code == 200

    assert len(captured) == LIST_QUERIES
