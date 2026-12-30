"""Native/HTMX chart entry, patient binding and side-effect-free refusal."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from apps.ehr import observation_services, workspace_views
from apps.ehr.longitudinal_values import CODES, ORIGINS, ProvenanceTag, unit_symbol
from apps.ehr.models import CopiedNoteBlock, MedicationStatement, Observation
from apps.ehr.observation_services import (
    ObservationInput,
    confirm_observation,
    record_observation,
)
from apps.ehr.packs import install_pack
from apps.identity.models import Clinic, User, UserClinicRole
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext

from ehr.longitudinal_support import chart_world, finalized, second_draft
from ehr.test_addenda import signed_in
from ehr.test_autosave import as_actor
from ehr.test_refusal_matrix import snapshot
from identity.permission_support import owner_context, permission_actor
from rbac_fixtures import RBAC_RAW_CREDENTIAL

if TYPE_CHECKING:
    from uuid import UUID

    from apps.ehr.timeline import TimelineFilters
    from django.http import HttpRequest

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)
# Each section with its shortcut: in the row, then behind "Mais".
ROW: Final = {
    "overview": "o",
    "timeline": "t",
    "encounters": "e",
    "medications": "m",
    "results": "r",
    "vitals": "v",
}
MORE: Final = {
    "documents": ("d", "Documents"),
    "plans": ("p", "Plans"),
    "forms": ("f", "Forms"),
    "messages": ("c", "Messages"),
    "specialty": ("s", "Specialty records"),
}
# Queries of one reply per section, measured before the chart was rebuilt.
READS: Final = {
    "overview": 104,
    "timeline": 102,
    "encounters": 107,
    "medications": 102,
    "results": 108,
    "vitals": 104,
    "documents": 102,
    "plans": 108,
    "forms": 101,
    "messages": 116,
    "specialty": 106,
}
TAB: Final = re.compile(r'name="tab" value="(\w+)" data-workspace-key="(\w)"')
BACK: Final = re.compile(r'id="patient-workspace-back" hx-preserve>(.*?)</div>')
NOTHING_RECORDED: Final = (
    "No observations recorded. Add measurements below; absence is not a normal finding."
)


def _url(graph: RbacGraph) -> str:
    return reverse("ehr:patient-workspace", kwargs={"clinic_id": graph.clinic_a})


def _reading(
    kind: str, value: str, origin: str = "observed", at: datetime | None = None
) -> ObservationInput:
    return ObservationInput(
        kind=kind,
        value=value,
        unit=CODES[kind].unit,
        provenance=origin,
        effective_at=at,
    )


def _observe(
    graph: RbacGraph,
    enrollment: UUID,
    reading: ObservationInput,
    *,
    confirmed: bool = False,
) -> None:
    with as_actor(graph, graph.physician):
        row = record_observation(
            clinic_id=graph.clinic_a, enrollment_id=enrollment, observation=reading
        )
    if confirmed:
        with as_actor(graph, graph.physician):
            confirm_observation(
                clinic_id=graph.clinic_a, observation_id=row.pk, expected_revision=1
            )


def _trend(html: str) -> str:
    """The kind on show, named alike by the picker and the chart; "" without a chart."""
    if 'id="vitals-trend"' not in html:
        assert 'id="trend-kind"' not in html
        return ""
    picker = html.split('id="trend-kind"')[1].split("</select>", maxsplit=1)[0]
    [kind] = re.findall(r'<option value="(\w+)" selected>', picker)
    code = CODES[kind]
    title = f'id="vitals-trend-title">{code.label} ({unit_symbol(code.unit)})<'
    assert title in html
    return str(kind)


def _text(html: str) -> str:
    return " ".join(strip_tags(html).split())


@pytest.mark.parametrize("enhanced", [False, True])
def test_unconfigured_timezone_refuses_without_committed_side_effects(
    rbac_graph: RbacGraph,
    superuser_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    enhanced: bool,
) -> None:
    world = chart_world(rbac_graph)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    original = workspace_views._filters

    def unconfigured(request: HttpRequest, clinic: Clinic) -> TimelineFilters:
        # NOT NULL excludes this stored state. Inject only the defensive input;
        # the real filter, actor/care checks and request transaction still run.
        local = Clinic.from_db("default", ("id", "timezone"), (clinic.pk, None))
        return original(request, local)

    with signed_in(rbac_graph.physician) as client:
        opened = client.post(url, {"action": "open", "enrollment_id": world.enrollment})
        assert opened.status_code == 200
        before_session = dict(client.session)
        before = snapshot(superuser_database_url)
        monkeypatch.setattr(workspace_views, "_filters", unconfigured)
        for body in ({}, {"action": "open", "enrollment_id": world.enrollment}):
            response = client.post(
                url, body, HTTP_HX_REQUEST="true" if enhanced else "false"
            )
            assert response.status_code == 403
            assert dict(client.session) == before_session
            assert settings.SESSION_COOKIE_NAME not in response.cookies
            assert snapshot(superuser_database_url) == before


def test_native_workspace_records_vitals_and_reconciles_medication(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    with signed_in(rbac_graph.physician) as client:
        opened = client.post(url, {"action": "open", "enrollment_id": world.enrollment})
        assert opened.status_code == 200
        vitals = client.post(
            url,
            {
                "action": "vitals",
                "tab": "vitals",
                "enrollment_id": world.enrollment,
                "vitals-temperature": "37,5",
                "vitals-weight": "70,0",
                "vitals-height": "175",
                "vitals-provenance": "reported_by_patient",
            },
        )
        assert vitals.status_code == 200
        assert "37,5" in vitals.content.decode()
        assert "22,86" in vitals.content.decode()
        # The stored UCUM code (Cel) prints as its symbol in the table and chart.
        assert "37,5 °C" in vitals.content.decode()
        title = f'id="vitals-trend-title">{gettext("Temperature")} (°C)<'
        assert title in vitals.content.decode()
        for tab in ("timeline", "encounters", "documents", "forms", "overview"):
            response = client.post(
                url,
                {"action": "tab", "tab": tab, "enrollment_id": world.enrollment},
                HTTP_HX_REQUEST="true",
            )
            assert response.status_code == 200
            assert b'id="patient-workspace"' in response.content
            assert b"<html" not in response.content
        medication = client.post(
            url,
            {
                "action": "medication",
                "tab": "medications",
                "enrollment_id": world.enrollment,
                "medication-text": "Medicamento sintético 28",
                "medication-dose_value": "5,0",
                "medication-dose_unit": "mg",
                "medication-route": "oral",
                "medication-times_per_day": "2",
                "medication-status": "unknown",
                "medication-provenance": "reported_by_patient",
            },
        )
        assert medication.status_code == 200
    with owner_context(rbac_graph.organization_a):
        rows = list(Observation.objects.filter(patient_id=world.patient))
        assert len(rows) == 4
        assert {row.provenance for row in rows} == {"reported_by_patient"}
        statement = MedicationStatement.objects.get(patient_id=world.patient)
    with signed_in(rbac_graph.physician) as client:
        confirmed = client.post(
            url,
            {
                "action": "reconcile",
                "tab": "medications",
                "enrollment_id": world.enrollment,
                "statement_id": statement.pk,
                "revision": 1,
                "status": "active",
                "reviewed": "yes",
            },
        )
        assert confirmed.status_code == 200
    with owner_context(rbac_graph.organization_a):
        statement.refresh_from_db()
        assert (statement.status, statement.origin, statement.provenance) == (
            "active",
            "reported_by_patient",
            "clinician_confirmed",
        )


@pytest.mark.parametrize("enhanced", [False, True])
def test_invalid_unit_keeps_input_and_does_not_select_or_write(
    rbac_graph: RbacGraph, enhanced: bool
) -> None:
    world = chart_world(rbac_graph)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    with signed_in(rbac_graph.physician) as client:
        before = dict(client.session)
        response = client.post(
            url,
            {
                "action": "observation",
                "tab": "vitals",
                "enrollment_id": world.enrollment,
                "observation-kind": "temperature",
                "observation-value": "37,5",
                "observation-unit": "kg",
                "observation-provenance": "observed",
            },
            HTTP_HX_REQUEST="true" if enhanced else "false",
        )
        assert response.status_code == 400
        assert (
            gettext("Choose a valid unit for this observation.")
            in response.content.decode()
        )
        assert b'value="37,5"' in response.content
        assert f"ehr.patient.{rbac_graph.clinic_a}" not in client.session
        assert f"workspace.patient.{rbac_graph.clinic_a}" not in client.session
        assert dict(client.session) == before
        assert settings.SESSION_COOKIE_NAME not in response.cookies
    with owner_context(rbac_graph.organization_a):
        assert not Observation.objects.exists()


def test_observation_scope_does_not_expose_narrative_or_future_tabs(
    rbac_graph: RbacGraph,
) -> None:
    actor, enrolled = permission_actor(rbac_graph, "nurse")
    nurse = User.objects.get(pk=actor)
    nurse.set_password(RBAC_RAW_CREDENTIAL)
    nurse.save(update_fields=("password",))
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    with signed_in(actor) as client:
        response = client.post(url, {"action": "open", "enrollment_id": enrolled})
        assert response.status_code == 200
        assert b'value="medications"' not in response.content
        assert b'value="encounters"' not in response.content
        for tab in (
            "medications",
            "encounters",
            "documents",
            "results",
            "plans",
            "messages",
        ):
            denied = client.post(
                url, {"action": "tab", "enrollment_id": enrolled, "tab": tab}
            )
            assert denied.status_code == 403


def test_results_plans_and_messages_tabs_read_their_owning_features(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    # Plans follow the workflow bundle (tasks.view), so the reader holds v2.
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.filter(
            clinic_id=rbac_graph.clinic_a, user_id=rbac_graph.physician
        ).update(workflow_bundle_version=2)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    with signed_in(rbac_graph.physician) as client:
        opened = client.post(url, {"action": "open", "enrollment_id": world.enrollment})
        assert opened.status_code == 200
        # Every section the reader may open is a live tab; none is a placeholder.
        tabs = opened.content.decode().split('class="patient-workspace-tabs"')[1]
        tabs = tabs.split("</nav>")[0]
        assert tabs.count('name="tab"') == 11
        assert "disabled" not in tabs
        for tab, empty in (
            ("results", "No result is filed for this patient yet."),
            (
                "plans",
                "No care plan for this patient. A plan starts from a finalized note.",
            ),
            (
                "messages",
                "No conversation with this patient. A conversation starts in "
                "Messages with a verified contact.",
            ),
        ):
            response = client.post(
                url, {"action": "tab", "tab": tab, "enrollment_id": world.enrollment}
            )
            assert response.status_code == 200
            html = response.content.decode()
            assert f'value="{tab}"' in html
            assert gettext(empty) in html
            # The phone select carries the same current section.
            assert f'<option value="{tab}" selected>' in html


def test_unknown_and_foreign_patient_selectors_have_identical_refusal(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_b})
    with signed_in(rbac_graph.physician) as client:
        replies = [
            client.post(url, {"action": "open", "enrollment_id": selector})
            for selector in (world.enrollment, uuid4())
        ]
        assert [reply.status_code for reply in replies] == [403, 403]
        assert replies[0].content == replies[1].content


@pytest.mark.parametrize("enhanced", [False, True])
def test_workspace_copies_and_reviews_the_exact_draft_revision(
    rbac_graph: RbacGraph, enhanced: bool
) -> None:
    world = chart_world(rbac_graph)
    source = finalized(rbac_graph, world.version)
    target = second_draft(rbac_graph, world, rbac_graph.physician)
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    body = {"enrollment_id": world.enrollment, "tab": "encounters"}
    with signed_in(rbac_graph.physician) as client:
        opened = client.post(
            url,
            {**body, "action": "tab"},
            HTTP_HX_REQUEST="true" if enhanced else "false",
        )
        assert opened.status_code == 200
        assert b'value="copy"' in opened.content
        copied = client.post(
            url,
            {
                **body,
                "action": "copy",
                "source_version_id": source.pk,
                "target_version_id": target.pk,
                "section": "subjective",
                "revision": 1,
                "command_id": uuid4(),
            },
            HTTP_HX_REQUEST="true" if enhanced else "false",
        )
        assert copied.status_code == 200
    with owner_context(rbac_graph.organization_a):
        block = CopiedNoteBlock.objects.get(target=target)
        assert block.reviewed_at is None
        assert block.inserted_revision == 2
    with signed_in(rbac_graph.physician) as client:
        reviewed = client.post(
            url,
            {
                **body,
                "action": "review_copy",
                "block_id": block.pk,
                "revision": 2,
                "reviewed": "yes",
            },
            HTTP_HX_REQUEST="true" if enhanced else "false",
        )
        assert reviewed.status_code == 200
    with owner_context(rbac_graph.organization_a):
        block.refresh_from_db()
        assert block.reviewed_revision == 2
        assert block.reviewed_by_id == rbac_graph.physician


@pytest.mark.parametrize(
    ("recorded", "shown"),
    [
        ({}, ""),
        ({"pain_present": "yes"}, ""),
        ({"weight": "70.5"}, "weight"),
        ({"spo2": "97", "heart_rate": "72"}, "heart_rate"),
        ({"temperature": "37.5", "diastolic_bp": "80"}, "diastolic_bp"),
        (
            {"systolic_bp": "120", "diastolic_bp": "80", "temperature": "37.5"},
            "systolic_bp",
        ),
    ],
    ids=["nothing", "no-number", "one", "code-order", "half-a-pressure", "pressure"],
)
def test_the_trend_opens_on_the_first_kind_with_a_value(
    rbac_graph: RbacGraph, recorded: dict[str, str], shown: str
) -> None:
    world = chart_world(rbac_graph)
    for kind, value in recorded.items():
        _observe(rbac_graph, world.enrollment, _reading(kind, value))
    with signed_in(rbac_graph.physician) as client:
        for tab in ("overview", "vitals"):
            body = {"action": "tab", "tab": tab, "enrollment_id": world.enrollment}
            html = client.post(_url(rbac_graph), body).content.decode()
            assert _trend(html) == shown
            assert html.count("data-observation-kind=") == len(recorded)
            # One worded empty state, and never an empty chart beside it.
            assert html.count(gettext(NOTHING_RECORDED)) == (not recorded)
            assert 'data-state-note="empty"' not in html
            assert html.count("data-work-start") == 1


@pytest.mark.parametrize(
    ("named", "shown"),
    [
        ("temperature", "temperature"),
        ("diastolic_bp", "diastolic_bp"),
        ("height", "height"),
        ("pain_present", "systolic_bp"),
        ("unknown", "systolic_bp"),
        ("", "systolic_bp"),
    ],
    ids=["later", "second", "never-recorded", "no-number", "not-a-kind", "none"],
)
def test_the_persons_own_trend_wins_and_survives_a_review(
    rbac_graph: RbacGraph, named: str, shown: str
) -> None:
    world = chart_world(rbac_graph)
    for kind, value in {
        "temperature": "37.5",
        "diastolic_bp": "80",
        "systolic_bp": "120",
    }.items():
        _observe(rbac_graph, world.enrollment, _reading(kind, value))
    body = {"tab": "vitals", "enrollment_id": world.enrollment}
    with signed_in(rbac_graph.physician) as client:
        html = client.post(
            _url(rbac_graph), {**body, "action": "filter", "trend_kind": named}
        ).content.decode()
        assert _trend(html) == shown
        # A kind without a value says so, under its own name.
        assert html.count('data-state-note="empty"') == (shown == "height")
        # The three forms of the section keep a choice, and never make one.
        kept = re.findall(r'type="hidden" name="trend_kind" value="(\w+)"', html)
        assert kept == ([named] * 5 if named == shown else [])
        review = html.split('value="confirm_observation"')[0].rsplit("<form", 1)[1]
        fields = dict(re.findall(r'name="(\w+)" value="([^"]*)"', review))
        confirmed = client.post(
            _url(rbac_graph), {**fields, "action": "confirm_observation"}
        )
        assert confirmed.status_code == 200
        assert _trend(confirmed.content.decode()) == shown


# 26 November 2025, 11:30 at the clinic, and how long before it a value was measured.
MOMENT: Final = datetime(2025, 11, 26, 11, 30, tzinfo=ZoneInfo("America/Sao_Paulo"))
TOGETHER: Final = timedelta()
HOUR: Final = timedelta(hours=1)
WEEKS: Final = timedelta(weeks=3)
WORDS: Final = {
    "systolic": "Systolic blood pressure",
    "diastolic": "Diastolic blood pressure",
    "weight": "Weight",
    "previous": "Previous",
    "observed": "Observed",
    "reported": "Reported by patient",
    "confirmed": "Confirmed",
    "origin": "Origin",
}


def _beside_the_trend(html: str) -> tuple[list[str], list[str]]:
    """The leading values and what is set apart as older, each with all its words."""
    leading, older = (
        html.partition(f'class="patient-workspace-{part}"')[2].partition("</dl>")[0]
        for part in ("newest", "older")
    )
    return (
        [_text(item) for item in leading.split("<div>")[1:]],
        [_text(item) for item in older.split("<div>")[1:]],
    )


@pytest.mark.parametrize(
    ("readings", "leading", "older"),
    [
        (
            [
                ("systolic_bp", "136", TOGETHER, "observed", False),
                ("diastolic_bp", "82", TOGETHER, "observed", False),
            ],
            [
                "{systolic} 136 mmHg 26/11/2025 11:30 {observed}",
                "{diastolic} 82 mmHg 26/11/2025 11:30 {observed}",
            ],
            [],
        ),
        (
            [
                ("systolic_bp", "136", TOGETHER, "observed", False),
                ("diastolic_bp", "82", WEEKS, "observed", False),
            ],
            ["{systolic} 136 mmHg 26/11/2025 11:30 {observed}"],
            ["{previous}: 5 de novembro de 2025, 11:30 {diastolic} 82 mmHg {observed}"],
        ),
        (
            [
                ("systolic_bp", "136", TOGETHER, "observed", False),
                ("diastolic_bp", "82", HOUR, "observed", False),
            ],
            ["{systolic} 136 mmHg 26/11/2025 11:30 {observed}"],
            [
                "{previous}: 26 de novembro de 2025, 10:30"
                " {diastolic} 82 mmHg {observed}"
            ],
        ),
        (
            [
                ("systolic_bp", "136", TOGETHER, "reported_by_patient", False),
                ("diastolic_bp", "82", HOUR, "observed", True),
            ],
            ["{systolic} 136 mmHg 26/11/2025 11:30 {reported}"],
            [
                "{previous}: 26 de novembro de 2025, 10:30"
                " {diastolic} 82 mmHg {confirmed} {origin}: {observed}"
            ],
        ),
        (
            [("diastolic_bp", "82", TOGETHER, "observed", False)],
            ["{diastolic} 82 mmHg 26/11/2025 11:30 {observed}"],
            [],
        ),
        (
            [
                ("systolic_bp", "129", TOGETHER, "observed", False),
                ("systolic_bp", "136", TOGETHER, "observed", False),
                ("diastolic_bp", "82", TOGETHER, "observed", False),
            ],
            [
                "{systolic} 136 mmHg 26/11/2025 11:30 {observed}",
                "{diastolic} 82 mmHg 26/11/2025 11:30 {observed}",
            ],
            [],
        ),
        (
            [
                ("systolic_bp", "136", WEEKS, "observed", True),
                ("diastolic_bp", "82", TOGETHER, "observed", False),
            ],
            ["{diastolic} 82 mmHg 26/11/2025 11:30 {observed}"],
            [
                "{previous}: 5 de novembro de 2025, 11:30"
                " {systolic} 136 mmHg {confirmed} {origin}: {observed}"
            ],
        ),
        (
            [
                ("systolic_bp", "136", TOGETHER, "observed", True),
                ("diastolic_bp", "82", TOGETHER, "reported_by_patient", False),
            ],
            [
                "{systolic} 136 mmHg 26/11/2025 11:30 {confirmed} {origin}: {observed}",
                "{diastolic} 82 mmHg 26/11/2025 11:30 {reported}",
            ],
            [],
        ),
        (
            [("weight", "70.5", TOGETHER, "reported_by_patient", True)],
            ["{weight} 70,5 kg 26/11/2025 11:30 {confirmed} {origin}: {reported}"],
            [],
        ),
    ],
    ids=[
        "one-moment",
        "weeks-apart",
        "an-hour-apart",
        "an-hour-and-a-review-apart",
        "one-half",
        "entered-twice",
        "the-other-half-newer",
        "one-moment-two-states",
        "another-kind",
    ],
)
def test_only_values_of_one_moment_stand_side_by_side(
    rbac_graph: RbacGraph,
    readings: list[tuple[str, str, timedelta, str, bool]],
    leading: list[str],
    older: list[str],
) -> None:
    world = chart_world(rbac_graph)
    for kind, value, before, origin, confirmed in readings:
        reading = _reading(kind, value, origin, MOMENT - before)
        _observe(rbac_graph, world.enrollment, reading, confirmed=confirmed)
    words = {name: gettext(msgid) for name, msgid in WORDS.items()}
    expected = tuple(
        [line.format(**words) for line in side] for side in (leading, older)
    )
    recorded = {kind for kind, *_ in readings}
    body = {"action": "filter", "tab": "overview", "enrollment_id": world.enrollment}
    with signed_in(rbac_graph.physician) as client:
        for named in ("", "systolic_bp", "diastolic_bp"):
            reply = client.post(_url(rbac_graph), {**body, "trend_kind": named})
            html = reply.content.decode()
            # Whichever half the chart draws; and nothing above a chart without values.
            nothing_to_show = named not in {"", *recorded}
            assert _beside_the_trend(html) == (
                ([], []) if nothing_to_show else expected
            )
            assert html.count('data-state-note="empty"') == nothing_to_show
            assert html.count("data-observation-kind=") == len(readings)


@pytest.mark.parametrize(
    ("reviewed_at", "clinic_time"),
    [
        (datetime(2025, 11, 27, 1, 30, tzinfo=UTC), "26/11/2025 22:30"),
        (datetime(2025, 11, 27, 3, 30, tzinfo=UTC), "27/11/2025 00:30"),
    ],
)
def test_every_origin_stays_in_words_beside_its_badge(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    reviewed_at: datetime,
    clinic_time: str,
) -> None:
    world = chart_world(rbac_graph)
    clock = SimpleNamespace(now=lambda: reviewed_at, is_naive=timezone.is_naive)
    monkeypatch.setattr(observation_services, "timezone", clock)
    # The database allows these eight pairs and no other: a new observation has the
    # provenance of its origin, and a review can only change that to confirmed.
    pairs = [(origin, confirmed) for origin in ORIGINS for confirmed in (False, True)]
    for minute, (origin, confirmed) in enumerate(pairs):
        reading = _reading(
            "heart_rate", "72", origin, MOMENT + timedelta(minutes=minute)
        )
        _observe(rbac_graph, world.enrollment, reading, confirmed=confirmed)
    with signed_in(rbac_graph.physician) as client:
        body = {"action": "open", "enrollment_id": world.enrollment}
        html = client.post(_url(rbac_graph), body).content.decode()
    rows = html.split("data-observation-kind=")[:0:-1]
    assert len(rows) == len(pairs) == 8
    for row, (origin, confirmed) in zip(rows, pairs, strict=True):
        cell = _text(row.split('class="observation-origin">')[1].split("</td>")[0])
        words = str(ProvenanceTag(origin).label)
        # In full and once: neither hidden nor repeated.
        assert cell.count(words) == 1, (origin, confirmed, cell)
        if confirmed:
            assert cell.startswith(f"{gettext('Confirmed')} {clinic_time}"), cell
            assert cell.endswith(f"{gettext('Origin')}: {words}"), cell
        else:
            assert cell == words
        assert ('value="confirm_observation"' in row) is not confirmed
        assert ('name="reviewed" value="yes" required' in row) is not confirmed


def test_five_sections_stand_behind_more_and_keep_their_commands(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.filter(
            clinic_id=rbac_graph.clinic_a, user_id=rbac_graph.physician
        ).update(workflow_bundle_version=2)
    behind = {key: shortcut for key, (shortcut, _name) in MORE.items()}
    with signed_in(rbac_graph.physician) as client:
        for tab in (*ROW, *MORE):
            body = {"action": "tab", "tab": tab, "enrollment_id": world.enrollment}
            html = client.post(_url(rbac_graph), body).content.decode()
            nav = html.split('class="patient-workspace-tabs"')[1].split("</nav>")[0]
            row, disclosure = nav.split("<details")
            assert dict(TAB.findall(row)) == ROW
            assert dict(TAB.findall(disclosure)) == behind
            # The same command as before, wherever the button stands.
            assert nav.count('name="action" value="tab"') == 11
            assert nav.count(f'name="enrollment_id" value="{world.enrollment}"') == 11
            assert nav.count('aria-current="page"') == 1
            assert re.search(rf'value="{tab}"[^>]* aria-current="page"', nav)
            # Closed, it still names the section on show.
            named = _text(disclosure.split("<summary")[1].split("</summary>")[0])
            open_here = gettext("More: %(section)s") % {
                "section": gettext(MORE[tab][1]) if tab in MORE else ""
            }
            assert named.endswith(open_here if tab in MORE else gettext("More"))
            picker = html.split('id="patient-workspace-section"')[1]
            options = re.findall(r'<option value="(\w+)"', picker.split("</select>")[0])
            assert options == [*ROW, *MORE]


def test_a_nurse_has_no_empty_more(rbac_graph: RbacGraph) -> None:
    actor, enrolled = permission_actor(rbac_graph, "nurse")
    nurse = User.objects.get(pk=actor)
    nurse.set_password(RBAC_RAW_CREDENTIAL)
    nurse.save(update_fields=("password",))
    with signed_in(actor) as client:
        html = client.post(
            _url(rbac_graph), {"action": "open", "enrollment_id": enrolled}
        ).content.decode()
    nav = html.split('class="patient-workspace-tabs"')[1].split("</nav>")[0]
    assert dict(TAB.findall(nav)) == {"overview": "o", "timeline": "t", "vitals": "v"}
    assert "<details" not in nav
    assert gettext("Your current access permits observation entry only.") in html


def test_no_section_reads_more_than_before(rbac_graph: RbacGraph) -> None:
    world = chart_world(rbac_graph)
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.filter(
            clinic_id=rbac_graph.clinic_a, user_id=rbac_graph.physician
        ).update(workflow_bundle_version=2)
    for kind, value in {"systolic_bp": "120", "diastolic_bp": "80"}.items():
        _observe(rbac_graph, world.enrollment, _reading(kind, value))
    reads = {}
    with signed_in(rbac_graph.physician) as client:
        for tab in (*ROW, *MORE):
            body = {"action": "tab", "tab": tab, "enrollment_id": world.enrollment}
            with CaptureQueriesContext(connection) as queries:
                reply = client.post(_url(rbac_graph), body, HTTP_HX_REQUEST="true")
            assert reply.status_code == 200
            reads[tab] = len(queries)
    assert reads == READS


def test_the_way_back_comes_with_the_page_and_stays_there(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    body = {"action": "tab", "tab": "vitals", "enrollment_id": world.enrollment}
    with signed_in(rbac_graph.physician) as client:
        page, section = (
            client.post(_url(rbac_graph), body, HTTP_HX_REQUEST=enhanced)
            for enhanced in ("false", "true")
        )
    path = reverse("scheduling:my-patients", args=(rbac_graph.clinic_a,))
    (link,) = BACK.findall(page.content.decode())
    assert f'href="{path}"' in link
    assert gettext("Back to patients") in link
    # An empty place for the link on the page, so no section asks for the menu.
    assert BACK.findall(section.content.decode()) == [""]


def _install_packs(graph: RbacGraph) -> None:
    with as_actor(graph, graph.clinic_admin):
        for key in ("pediatrics", "procedures"):
            install_pack(clinic_id=graph.clinic_a, pack_key=key, version=1)


@pytest.mark.parametrize(
    ("tab", "action", "fields"),
    [
        ("vitals", "observation", ["kind", "value", "unit", "provenance"]),
        (
            "medications",
            "medication",
            [
                "text",
                "dose_value",
                "dose_unit",
                "route",
                "times_per_day",
                "status",
                "provenance",
            ],
        ),
        (
            "specialty",
            "immunization",
            ["vaccine", "administered_on", "dose", "provenance"],
        ),
        ("specialty", "procedure", ["plan", "consent_document_id"]),
    ],
)
def test_a_refused_form_names_each_wrong_field_in_its_summary(
    rbac_graph: RbacGraph, tab: str, action: str, fields: list[str]
) -> None:
    world = chart_world(rbac_graph)
    _install_packs(rbac_graph)
    body = {
        "action": action,
        "tab": tab,
        "enrollment_id": world.enrollment,
        # A specialty record belongs to an open visit; without it nothing is read.
        f"{action}-encounter_id": world.version.document.encounter_id,
    }
    with signed_in(rbac_graph.physician) as client:
        reply = client.post(_url(rbac_graph), body)
    assert reply.status_code == 400
    # One box takes the focus. It says what is wrong with every field, and leads there.
    _, *summaries = reply.content.decode().split("data-focus-error")
    assert len(summaries) == 1
    lines = summaries[0].split("</div>")[0].split("<p>")[1:]
    assert [re.findall(r'<a href="#([\w-]+)">', line) for line in lines] == [
        [f"id_{action}-{name}"] for name in fields
    ]
    assert all(re.search(r"\w+: \w+", _text(line)) for line in lines)


def test_each_form_beside_a_linked_summary_names_its_address(
    rbac_graph: RbacGraph,
) -> None:
    # A followed link stays in the address. A form without one of its own would send
    # it along, and the next refusal would open at the old field, not at the summary.
    world = chart_world(rbac_graph)
    _install_packs(rbac_graph)
    _observe(rbac_graph, world.enrollment, _reading("temperature", "37.5"))
    url = _url(rbac_graph)
    review = {"overview": "confirm_observation", "vitals": "confirm_observation"}
    with signed_in(rbac_graph.physician) as client:
        for tab in ("overview", "vitals", "medications", "specialty"):
            body = {"action": "tab", "tab": tab, "enrollment_id": world.enrollment}
            html = client.post(url, body).content.decode()
            page = html.split('id="patient-workspace"')[1]
            assert f'value="{review.get(tab, tab)}"' in page
            assert [
                form
                for form in re.findall(r"<form\b[^>]*>", page)
                if not re.search(r' action="/[^"#]+"', form)
            ] == []
            # Those of the record itself post to its own address, as before.
            own = [form.split("</form>")[0] for form in page.split("<form")[1:]]
            own = [form for form in own if 'name="enrollment_id"' in form]
            assert len(own) > len(ROW)
            assert all(f' action="{url}"' in form for form in own)
