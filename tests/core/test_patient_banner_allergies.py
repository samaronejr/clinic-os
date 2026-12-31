"""The patient bar names the active allergies, for whoever may read them today."""

from __future__ import annotations

import re
from html import unescape
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from apps.core.patient_context import PHONE_LETTERS, WIDE_LETTERS, allergy_line
from apps.ehr.history import HistoryChange, save_history
from apps.ehr.models import HistoryAssessment
from apps.ehr.workspace_presenter import TABS
from apps.identity.models import UserClinicRole
from apps.intake import services
from apps.intake.models import PatientClinicEnrollment
from apps.tenancy.db import tenant_context
from django.urls import reverse
from django.utils.translation import gettext

from ehr.longitudinal_support import chart_world
from ehr.test_addenda import clinician, signed_in
from ehr.test_autosave import as_actor, audit_types, registration
from identity.lifecycle_test_support import session_key, verified_client
from identity.permission_support import owner_context
from patient_service_support import runtime_role
from patients.duplicate_history_support import retained_histories
from renewal.test_document_artifacts import seed_rendered

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

LONG = "Dipirona: urticária generalizada trinta minutos depois"
MANY = tuple(f"Substância sintética {number}" for number in range(1, 9))


@pytest.mark.parametrize(
    ("names", "phone", "wide"),
    [
        (("Dipirona (urticária)",), "Dipirona (urticária)", "Dipirona (urticária)"),
        (("Dipirona", "Látex"), "Dipirona; Látex", "Dipirona; Látex"),
        (
            ("Dipirona (urticária)", "Penicilina (edema de glote)"),
            "Dipirona (urticária) e mais 1",
            "Dipirona (urticária); Penicilina (edema de glote)",
        ),
        (
            ("Dipirona sintética", "Látex sintético"),
            "Dipirona sintética e mais 1",
            "Dipirona sintética; Látex sintético",
        ),
        ((LONG,), "Dipirona: urticária generalizada…", LONG),
        (MANY, "Substância sintética 1 e mais 7", f"{'; '.join(MANY[:2])} e mais 6"),
    ],
    ids=["one", "two-short", "two-reactions", "two", "one-long", "many"],
)
def test_the_line_names_as_many_as_it_holds_and_opens_the_rest(
    names: tuple[str, ...], phone: str, wide: str
) -> None:
    line = allergy_line(names)
    assert line is not None
    assert (line.phone, line.wide) == (phone, wide)
    assert len(f"{line.label}: {line.phone}") <= PHONE_LETTERS
    assert len(f"{line.label}: {line.wide}") <= WIDE_LETTERS
    # Whatever a line leaves out stands whole behind it.
    shown = "; ".join(names)
    assert line.everything == (() if phone == wide == shown else names)


def bar(html: str) -> str:
    """The words of the bar's indicators, as the page has them."""
    banner = html.split("data-patient-banner", 1)[1].split("</section>", 1)[0]
    flags = banner.split('class="patient-banner-flags"', 1)[1].split("</ul>", 1)[0]
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", flags.split(">", 1)[1])).split())


def declare(graph: RbacGraph, encounter: UUID, *descriptions: str) -> None:
    for revision, description in enumerate(descriptions):
        change = HistoryChange(
            kind="allergy",
            expected_revision=revision,
            state="documented",
            description=description,
            status="active",
            reason="Relato sintético",
        )
        with as_actor(graph, graph.physician):
            save_history(
                clinic_id=graph.clinic_a, encounter_id=encounter, change=change
            )


def declare_none(graph: RbacGraph, encounter: UUID) -> None:
    change = HistoryChange(
        kind="allergy",
        expected_revision=0,
        state="none_documented",
        description="",
        status="",
        reason="Avaliação sintética",
    )
    with as_actor(graph, graph.physician):
        save_history(clinic_id=graph.clinic_a, encounter_id=encounter, change=change)


def test_every_clinical_page_names_the_same_allergies(rbac_graph: RbacGraph) -> None:
    """The visit, each section of the chart, and the prescription up to its review."""
    scope, document = seed_rendered(rbac_graph)
    encounter = UUID(str(scope["encounter_id"]))
    registration(rbac_graph, rbac_graph.physician, rbac_graph.clinic_a)
    declare(rbac_graph, encounter, "Látex <luvas>", "Dipirona (urticária)")
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.filter(
            clinic_id=rbac_graph.clinic_a, user_id=rbac_graph.physician
        ).update(workflow_bundle_version=2)
        enrolled = PatientClinicEnrollment.objects.get(
            clinic_id=rbac_graph.clinic_a, patient_id=scope["patient_id"]
        ).pk
    clinic = {"clinic_id": rbac_graph.clinic_a}
    chart = reverse("ehr:patient-workspace", kwargs=clinic)
    with signed_in(rbac_graph.physician) as client:
        visit = client.post(
            reverse("ehr:encounter", kwargs=clinic),
            {"action": "show", "encounter_id": encounter},
        )
        pages = {
            "draft": client.get(
                reverse(
                    "prescription:draft-encounter",
                    kwargs={**clinic, "encounter_id": encounter},
                )
            ),
            "review": client.get(
                reverse(
                    "prescription:review", kwargs={**clinic, "document_id": document.pk}
                )
            ),
        }
        for tab, _label, _shortcut in TABS:
            section = {"action": "tab", "tab": tab, "enrollment_id": enrolled}
            pages[tab] = client.post(chart, section)
    said = bar(visit.content.decode())
    names = "Dipirona (urticária); Látex <luvas>"
    assert said.startswith(f"{gettext('Allergies')}: ")
    assert names in said
    for name, page in pages.items():
        assert (name, page.status_code) == (name, 200)
        assert names in bar(page.content.decode()), name


@pytest.mark.parametrize("other", ["none_documented", "not_assessed"])
@pytest.mark.parametrize("holder", [0, 1], ids=["older-record", "newer-record"])
def test_a_merged_patients_allergy_shows_whichever_record_has_it(
    rbac_graph: RbacGraph, holder: int, other: str
) -> None:
    """Each record keeps its own assessment, but every page speaks for the person."""
    world = retained_histories(rbac_graph, services)
    declare(rbac_graph, world.encounter_ids[holder], "Penicilina (choque)")
    if other == "none_documented":
        declare_none(rbac_graph, world.encounter_ids[1 - holder])
    reviewer = verified_client(rbac_graph)
    with (
        runtime_role(),
        tenant_context(rbac_graph.clinic_admin, rbac_graph.organization_a),
        services.duplicate_review_session(
            clinic_id=rbac_graph.clinic_a, session_key=session_key(reviewer)
        ),
    ):
        services.adjudicate_duplicate(
            clinic_id=rbac_graph.clinic_a,
            candidate_id=world.candidate.pk,
            decision="merge",
            survivor_patient_id=world.first.patient.pk,
            field_choices={},
            reason="Synthetic retained-history adjudication",
        )
    clinic = {"clinic_id": rbac_graph.clinic_a}
    consultation = reverse("ehr:encounter", kwargs=clinic)
    chart = reverse("ehr:patient-workspace", kwargs=clinic)
    with signed_in(rbac_graph.physician) as client:
        pages = {
            "older visit": client.post(
                consultation, {"action": "show", "encounter_id": world.encounter_ids[0]}
            ),
            "newer visit": client.post(
                consultation, {"action": "show", "encounter_id": world.encounter_ids[1]}
            ),
            "chart": client.post(
                chart, {"action": "open", "enrollment_id": world.first.enrollment.pk}
            ),
        }
        history = reverse("ehr:history", kwargs=clinic)
        lists = [
            client.post(history, {"action": "open", "encounter_id": visit}, follow=True)
            for visit in world.encounter_ids
        ]
    said = {name: bar(page.content.decode()) for name, page in pages.items()}
    for words in said.values():
        assert words.startswith("Alergia: Penicilina (choque)"), said
    # The heading over the list of allergies, before every entry of both records.
    headings = [
        re.findall(
            r'data-kind="allergy" data-state="(\w+)".*?<p class="feedback">(.*?) · ',
            page.content.decode(),
            re.DOTALL,
        )
        for page in lists
    ]
    documented = HistoryAssessment.State.DOCUMENTED
    assert headings == [[(documented.value, documented.label)]] * 2


def test_who_may_not_read_the_history_gets_no_word_about_allergies(
    rbac_graph: RbacGraph,
) -> None:
    """She may open the chart. The bar neither reads for her nor hints at it."""
    world = chart_world(rbac_graph)
    declare(rbac_graph, world.version.document.encounter_id, "Dipirona")
    # Of the care team, but without a visit or a note of this patient.
    reader = clinician(rbac_graph, "physician", world.enrollment)
    before = len(audit_types(rbac_graph))
    with signed_in(reader) as client:
        page = client.post(
            reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a}),
            {"action": "open", "enrollment_id": world.enrollment},
        )
    assert page.status_code == 200
    html = page.content.decode()
    assert "data-patient-banner" in html
    assert "Dipirona" not in html
    assert "badge--error" not in html.split("data-patient-banner", 1)[1][:4000]
    assert not {"ehr.history.viewed", "ehr.access.denied"} & set(
        audit_types(rbac_graph)[before:]
    )


def test_the_chart_reads_the_allergies_once_and_on_record(
    rbac_graph: RbacGraph,
) -> None:
    world = chart_world(rbac_graph)
    declare(rbac_graph, world.version.document.encounter_id, "Dipirona")
    before = len(audit_types(rbac_graph))
    url = reverse("ehr:patient-workspace", kwargs={"clinic_id": rbac_graph.clinic_a})
    body = {"action": "open", "enrollment_id": world.enrollment}
    with signed_in(rbac_graph.physician) as client:
        assert "Alergia: Dipirona" in bar(client.post(url, body).content.decode())
        # Another section comes without the bar, which stays on the page.
        client.post(url, {**body, "tab": "vitals"}, HTTP_HX_REQUEST="true")
    assert audit_types(rbac_graph)[before:].count("ehr.history.viewed") == 1
