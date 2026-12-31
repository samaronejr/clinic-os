"""Civil dates, instants and refreshes must agree across clinic surfaces."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import pytest
from apps.core.templatetags import workspace
from apps.identity.delegates import switch_delegate
from apps.identity.onboarding import ProviderStatus
from apps.identity.recovery_exercise import RecoveryExercise
from apps.identity.templatetags import clinic_locale
from apps.intake import portal, views
from apps.intake.patient_access import patient_session_context
from apps.intake.patient_search import PatientSearchItem, PatientSearchPage
from apps.providers.labels import CAPABILITY_LABELS
from apps.retention.forms import HoldForm, PolicyForm
from apps.retention.models import (
    RECORD_CLASS_LABELS,
    RECORD_CLASSES,
    LegalHold,
    RetentionPolicy,
)
from apps.retention.services import DisposalDecision
from apps.scheduling.access import AppointmentAccessDeniedError
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext

from patient_http_support import patient_list_url, receptionist_client
from patient_service_support import runtime_role
from patients.delegate_support import active_grant, delegate_world

if TYPE_CHECKING:
    from pathlib import Path

    from django.test import RequestFactory

    from rbac_fixtures import RbacGraph

INSTANT = datetime(2027, 1, 1, 2, 14, tzinfo=UTC)
ZONES = (("America/Sao_Paulo", "23:14"), ("America/Manaus", "22:14"))


@pytest.mark.parametrize(
    ("zone", "label"),
    [
        ("Sao_Paulo", "Brasília time"),
        ("Bahia", "Brasília time"),
        ("Fortaleza", "Brasília time"),
        ("Recife", "Brasília time"),
        ("Belem", "Brasília time"),
        ("Maceio", "Brasília time"),
        ("Araguaina", "Brasília time"),
        ("Manaus", "Manaus time"),
        ("Cuiaba", "Cuiabá time"),
        ("Rio_Branco", "Acre time"),
        ("Noronha", "Fernando de Noronha time"),
    ],
)
def test_zone_label(zone: str, label: str) -> None:
    assert clinic_locale.zone_label(f"America/{zone}") == gettext(label)


@pytest.mark.parametrize(
    ("key", "label"),
    [
        ("UTC", "Horário da clínica"),
        ("GMT", "Horário da clínica"),
        ("Etc/GMT+4", "Horário da clínica"),
        ("EST", "Horário da clínica"),
        ("US/Eastern", "Horário da clínica"),
        ("America/Argentina/Buenos_Aires", "Horário local (Buenos Aires)"),
        ("Europe/Lisbon", "Horário local (Lisbon)"),
    ],
)
def test_rendered_zone_names_distinguish_cities_from_clock_keys(
    key: str, label: str
) -> None:
    html = render_to_string(
        "scheduling/patient_offers.html",
        {"scope": {"clinic_name": "Sintética", "timezone": key}},
    )
    assert f"Sintética · {label}" in strip_tags(html)
    assert key not in strip_tags(html)
    assert "GMT+4" not in strip_tags(html)


def test_other_zone_and_picker_keep_machine_identifier_out_of_visible_text() -> None:
    zone = "America/Argentina/Buenos_Aires"
    label = "Horário local (Buenos Aires)"
    assert clinic_locale.zone_label(zone) == label
    html = render_to_string("includes/components/datetime.html", {"timezone": zone})
    assert f'data-timezone="{zone}"' in html
    assert label in strip_tags(html)
    assert zone not in strip_tags(html)


@pytest.mark.parametrize(
    ("day", "weekday"),
    [
        (21, "segunda"),
        (22, "terça"),
        (23, "quarta"),
        (24, "quinta"),
        (25, "sexta"),
        (26, "sábado"),
        (27, "domingo"),
    ],
)
def test_day_words(day: int, weekday: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: INSTANT)
    with timezone.override("America/Manaus"):
        civil = date(2026, 12, day)
        expected = f"{weekday}, {day} de dezembro"
        assert clinic_locale.day_words(civil) == expected
        assert clinic_locale.day_words(f"{civil}T00:01") == expected
        assert clinic_locale.day_words(civil.isoformat()) == expected


def test_year_boundary_uses_the_active_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: INSTANT)
    with timezone.override("America/Sao_Paulo"):
        assert clinic_locale.day_words(INSTANT) == "quinta, 31 de dezembro"
        assert (
            clinic_locale.day_words(date(2027, 1, 1)) == "sexta, 1 de janeiro de 2027"
        )
    with timezone.override("America/Noronha"):
        assert clinic_locale.day_words(INSTANT) == "sexta, 1 de janeiro"


@pytest.mark.django_db(transaction=True)
def test_only_a_booking_session_can_name_its_zone(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    grant = active_grant(rbac_graph, world, operations=("enrollment_view", "records"))
    with runtime_role(), patient_session_context(world.session_id):
        assert portal.patient_timezone() == "America/Sao_Paulo"
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=grant.grant_id)
    with runtime_role(), patient_session_context(world.session_id):
        assert portal.patient_timezone() == ""


def test_missing_booking_scope_is_not_a_blanket_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied() -> None:
        raise AppointmentAccessDeniedError

    def unexpected() -> None:
        raise RuntimeError

    monkeypatch.setattr(portal, "patient_booking_scope", lambda: None)
    assert portal.patient_timezone() == ""
    monkeypatch.setattr(portal, "patient_booking_scope", denied)
    assert portal.patient_timezone() == ""
    monkeypatch.setattr(portal, "patient_booking_scope", unexpected)
    with pytest.raises(RuntimeError):
        portal.patient_timezone()


@pytest.mark.parametrize(("zone", "hour"), [*ZONES, ("", "23:14")])
@pytest.mark.parametrize(
    ("page", "context"),
    [
        ("intake/patient_preferences", {"overview": {"expires_at": INSTANT}}),
        ("intake/patient_home_v1", {"overview": {"enrolled_at": INSTANT}}),
        ("consent/patient", {"disclosures": [{"recorded_at": INSTANT}]}),
        ("intake/data_requests", {"requests": [{"row": {"received_at": INSTANT}}]}),
        (
            "intake/questionnaires",
            {
                "response": {"state": "draft"},
                "carry_sources": [{"submitted_at": INSTANT}],
            },
        ),
        ("retention/patient_records", {"records": [{"finalized_at": INSTANT}]}),
        ("prescription/patient_documents", {"documents": [{"issued_at": INSTANT}]}),
        ("teleconsult/patient", {"past_rows": [{"session": {"created_at": INSTANT}}]}),
        ("orders/patient_results", {"results": [{"created_at": INSTANT}]}),
    ],
)
def test_patient_instants(
    page: str, context: dict[str, object], zone: str, hour: str
) -> None:
    html = render_to_string(f"{page}.html", {**context, "patient_timezone": zone})
    text = strip_tags(html)
    expected = (
        "31/12/2026" if page == "orders/patient_results" else f"31/12/2026 {hour}"
    )
    assert expected in text
    assert "01/01/2027" not in text
    notice = gettext("Times are shown in Brasília time.")
    assert text.count(notice) == int(not zone)
    if not zone:
        assert text.index(expected) < text.index(notice)


@pytest.mark.parametrize(("zone", "hour"), [*ZONES, ("", "23:14")])
def test_portal_deadline_uses_the_local_year_only_when_ending_soon(
    zone: str, hour: str
) -> None:
    context = {"patient_timezone": zone, "overview": {"expires_at": INSTANT}}
    template = "intake/patient_home.html"
    expected = f"Seu acesso termina às {hour} · 31/12/2026"
    notice = gettext("Times are shown in Brasília time.")
    regular = strip_tags(render_to_string(template, {**context, "ending_soon": False}))
    assert "Seu acesso termina" not in regular
    assert notice not in regular
    html = render_to_string(template, {**context, "ending_soon": True})
    text = strip_tags(html)
    assert expected in text
    assert "01/01/2027" not in text
    assert text.count(notice) == int(not zone)
    if not zone:
        assert f"{expected}<br>{notice}" in html
    else:
        assert f"{expected} · {clinic_locale.zone_label(zone)}" in text


@pytest.mark.parametrize(
    ("page", "context"),
    [
        (
            "prescription/verify",
            {"result": {"document_version": 1, "issued_at": INSTANT}},
        ),
        ("identity/sessions", {"sessions": [{"last_seen": INSTANT}]}),
    ],
)
def test_no_clinic(page: str, context: dict[str, object]) -> None:
    text = strip_tags(render_to_string(f"{page}.html", context))
    assert "31/12/2026 23:14" in text
    assert gettext("Brasília time") in text
    assert "UTC" not in text


@pytest.mark.django_db
@pytest.mark.parametrize(("zone", "hour"), ZONES)
def test_portal_access_in_staff_workspace(
    rf: RequestFactory, monkeypatch: pytest.MonkeyPatch, zone: str, hour: str
) -> None:
    clinic = {"id": uuid4(), "timezone": zone}
    monkeypatch.setattr(
        workspace, "resolve_workspace", lambda request: {"clinic": clinic}
    )
    html = render_to_string(
        "intake/patient_access_manage.html",
        {"overview": {}, "session_rows": [{"created_at": INSTANT}]},
        request=rf.get("/"),
    )
    assert f"31/12/2026 {hour}" in strip_tags(html)


@pytest.mark.django_db
def test_retention_eligibility_crosses_new_year_in_the_clinic(
    rf: RequestFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clinic = {"id": uuid4(), "timezone": "America/Manaus"}
    monkeypatch.setattr(
        workspace, "resolve_workspace", lambda request: {"clinic": clinic}
    )
    decision = DisposalDecision(
        allowed=True, reason_code="eligible", eligible_at=INSTANT
    )
    html = render_to_string(
        "retention/status.html", {"disposal": decision}, request=rf.get("/")
    )
    assert "Elegível desde 31/12/2026 22:14." in strip_tags(html)


def test_retention_says_every_record_class_in_words(rf: RequestFactory) -> None:
    policies = [RetentionPolicy(record_class=key, version=1) for key in RECORD_CLASSES]
    context = {
        "can_manage": True,
        "policies": policies,
        "holds": [LegalHold(record_class=key) for key in RECORD_CLASSES],
        "policy_form": PolicyForm(),
        "hold_form": HoldForm(),
    }
    html = render_to_string("retention/status.html", context, request=rf.get("/"))
    text = strip_tags(html)
    for key in RECORD_CLASSES:
        assert key not in text
        assert html.count(f'<option value="{key}">') == 2
        # Both lists and both selects.
        assert text.count(str(RECORD_CLASS_LABELS[key])) >= 4


def test_first_steps_say_every_capability_in_words(rf: RequestFactory) -> None:
    context = {
        "clinic_id": uuid4(),
        "steps": [{"key": "provider_connections", "label": "", "completed": False}],
        "providers": [
            ProviderStatus(key=key, state="sandbox", live_eligible=False)
            for key in (*CAPABILITY_LABELS, "unknown_key")
        ],
    }
    html = render_to_string("identity/onboarding.html", context, request=rf.get("/"))
    printed = re.findall(r"<li>([^<]*?): ", html)
    words = [str(label) for label in CAPABILITY_LABELS.values()]
    assert printed == [*words, gettext("Other")]


def test_the_recovery_day_reads_as_a_day() -> None:
    html = render_to_string(
        "identity/includes/recovery_exercise.html",
        {"recovery_exercise": RecoveryExercise("recorded", finished_on="2026-11-11")},
    )
    assert "2026-11-11" not in html
    assert "11 de novembro" in html


@pytest.mark.django_db(transaction=True)
def test_unification_date_matches_on_the_page_and_on_refresh(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = receptionist_client(rbac_graph)
    row = PatientSearchItem(uuid4(), "Synthetic", date(1980, 1, 1), unified_at=INSTANT)
    results = PatientSearchPage((row,), page=1, total=1, page_count=1)
    monkeypatch.setattr(views, "search_patients", lambda **kwargs: results)
    url = patient_list_url(rbac_graph.clinic_a)
    with runtime_role():
        for headers in ({}, {"HX-Request": "true"}):
            response = client.post(url, {"q": "Synthetic", "page": 1}, headers=headers)
            assert response.status_code == 200
            assert (b"<main" in response.content) == (not headers)
            assert b"31/12/2026" in response.content
            assert b"01/01/1980" in response.content


@pytest.mark.parametrize(
    "partial",
    [
        "workflows/partials/inbox_board",
        "workflows/partials/today_board",
        "scheduling/partials/reception_board",
        "scheduling/partials/agenda_grid",
    ],
)
def test_empty_partial_uses_server_time_without_the_shell(
    partial: str, rf: RequestFactory
) -> None:
    clinic = {"timezone": "America/Manaus"}
    context = {
        "clinic_id": uuid4(),
        "clinic": clinic,
        "screen": {"clinic": clinic},
        "page": {"items": ()},
        "board": {"view": "list", "timezone_key": clinic["timezone"]},
    }
    with patch("django.template.defaulttags.datetime") as clock:
        clock.now.side_effect = INSTANT.astimezone
        html = render_to_string(f"{partial}.html", context, request=rf.get("/"))
    assert html.count("data-refreshed-at") == 1
    assert "Atualizado às 22:14" in strip_tags(html)
