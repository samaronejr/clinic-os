from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, Final
from uuid import uuid4

import pytest
from apps.identity.models import UserClinicRole
from apps.intake.demographics import DEMOGRAPHICS_FIELD_VALUES
from apps.intake.forms import PatientCreateForm
from apps.intake.models import Patient, PatientClinicEnrollment
from apps.intake.services import register_patient
from apps.tenancy.db import tenant_context
from django.contrib.staticfiles import finders
from django.db import connection
from django.middleware.csrf import (
    CSRF_ALLOWED_CHARS,
    CSRF_SECRET_LENGTH,
    CSRF_TOKEN_LENGTH,
)
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.utils.formats import date_format
from django.utils.translation import gettext

from accessible_document import Document
from ehr.test_autosave import care_team, registration
from identity.permission_support import owner_context
from otp_test_support import runtime_role
from patient_http_support import (
    patient_create_url,
    patient_list_url,
    receptionist_client,
    seed_patients,
    verified_physician_client,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

    from django.test import Client

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

SEEDED: Final = tuple(f"Marina Synthetic P{index:03d}" for index in range(30))
# Mirror of patient_http_support.seed_patients birth dates (days 1-27 of
# January 1990): asserted against the rows actually read back so the leak
# checks can never pass on an empty or drifted fixture set.
EXPECTED_SEEDED_BIRTH_DATES: Final = frozenset(
    date(1990, 1, day) for day in range(1, 28)
)
CSRF_TOKEN_PATTERN: Final = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')
ENROLLMENT_INPUT_PATTERN: Final = re.compile(r'name="enrollment_id" value="([^"]+)"')
VALID_CPF: Final = "52998224725"
ROW: Final = re.compile(r'<tr role="row">(\s*<th scope="row".*?)</tr>', re.DOTALL)
MORE: Final = re.compile(r"<details[^>]*>(.*?)</details>", re.DOTALL)
FORM_TARGET: Final = re.compile(r'<form method="post" action="([^"]*)"')
SUBMIT: Final = re.compile(r'<button[^>]*type="submit"')
# What the search service and the permission check of one row cost.
QUERIES_PER_ROW: Final = 17


def _unmask_csrf_token(token: str) -> str:
    """Mirror django.middleware.csrf._unmask_cipher_token (not stubbed).

    django-stubs exposes the length/charset constants but not the unmask
    helper, so the identical algorithm is repeated here: the first half is
    a mask applied character-wise over CSRF_ALLOWED_CHARS.
    """
    mask, cipher = token[:CSRF_SECRET_LENGTH], token[CSRF_SECRET_LENGTH:]
    pairs = zip(
        (CSRF_ALLOWED_CHARS.index(x) for x in cipher),
        (CSRF_ALLOWED_CHARS.index(x) for x in mask),
        strict=True,
    )
    return "".join(CSRF_ALLOWED_CHARS[x - y] for x, y in pairs)


def _without_known_identifiers(text: str, identifiers: Iterable[str]) -> str:
    """Blank only the exact identifier values this page legitimately renders.

    Exemption is by literal value, never by shape: a birth year spliced into
    a UUID-shaped string must still be caught, so pattern scrubbing is
    forbidden (hosted CI run 36091656875 showed real UUIDs can contain the
    year).
    """
    scrubbed = text
    for identifier in identifiers:
        scrubbed = scrubbed.replace(identifier, "")
    return scrubbed


def _search_page(graph: RbacGraph) -> tuple[bytes, str]:
    """Post the seeded search and return the body plus the CSRF cookie secret."""
    client, receptionist = receptionist_client(graph)
    seed_patients(graph, receptionist.pk, graph.clinic_a, SEEDED)
    with runtime_role():
        response = client.post(
            patient_list_url(graph.clinic_a),
            {"q": "Marina", "page": "1"},
        )
    assert response.status_code == 200
    csrf_cookie = client.cookies.get("csrftoken")
    assert csrf_cookie is not None
    csrf_secret = csrf_cookie.value
    if len(csrf_secret) == CSRF_TOKEN_LENGTH:
        # Django <4.0 masked the secret before storing it in the cookie.
        csrf_secret = _unmask_csrf_token(csrf_secret)
    assert len(csrf_secret) == CSRF_SECRET_LENGTH
    return response.content, csrf_secret


def test_blank_search_screen_meets_the_dom_accessibility_contract(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.get(patient_list_url(rbac_graph.clinic_a))

    document = Document(response.content)
    assert response.status_code == 200
    assert len(document.tagged("h1")) == 1
    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()
    document.assert_every_control_is_labelled()
    document.assert_every_form_is_post_with_csrf()
    assert document.attributes_for("id_q")["aria-describedby"] == "patient-search-help"
    assert b'<a class="skip-link" href="#main-content">' in response.content


def test_search_results_expose_an_accessible_table_and_pagination(
    rbac_graph: RbacGraph,
) -> None:
    content, csrf_secret = _search_page(rbac_graph)
    document = Document(content)

    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()
    document.assert_every_form_is_post_with_csrf()
    caption = gettext("Registry matches in this clinic")
    assert (
        f'<caption class="visually-hidden" id="patient-results-caption">{caption}'
        "</caption>"
    ).encode() in content
    region = [
        attributes
        for attributes in document.tagged("div")
        if attributes.get("role") == "region"
    ]
    assert [item.get("aria-labelledby") for item in region] == [
        "patient-results-caption"
    ]
    assert region[0].get("tabindex") == "0"
    status = document.attributes_for("patient-results-status")
    assert status["role"] == "status"
    assert status["tabindex"] == "-1"
    assert "autofocus" in status
    headers = document.tagged("th")
    assert {attributes.get("scope") for attributes in headers} == {"col", "row"}
    assert {attributes.get("role") for attributes in headers} == {
        "columnheader",
        "rowheader",
    }
    # Birth dates are table cells only: never status text, labels or
    # attributes. Check the seeded patients' birth year plus every rendered
    # date format. The year check sees text with only the page's known
    # opaque identifiers removed; the rendered-date checks see raw text.
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        raw_birth_dates = list(
            Patient.objects.filter(
                organization_id=rbac_graph.organization_a
            ).values_list("birth_date", flat=True)
        )
        # Patient.birth_date stays nullable (models.py intake_patient.birth_date
        # null=True), so the ORM type is Optional; every row here comes from
        # seeded fixtures, which always supply a date — prove it before
        # narrowing for the year and rendering checks.
        assert None not in raw_birth_dates
        birth_dates = [
            birth_date for birth_date in raw_birth_dates if birth_date is not None
        ]
        enrollment_ids = [
            str(enrollment_id)
            for enrollment_id in PatientClinicEnrollment.objects.filter(
                clinic_id=rbac_graph.clinic_a
            ).values_list("id", flat=True)
        ]
    assert birth_dates
    assert set(birth_dates) >= EXPECTED_SEEDED_BIRTH_DATES
    expected_years = {item.year for item in EXPECTED_SEEDED_BIRTH_DATES}
    assert {item.year for item in birth_dates} == expected_years
    birth_years = {str(year) for year in expected_years}
    rendered_dates = {
        rendered
        for birth_date in birth_dates
        for rendered in (
            birth_date.isoformat(),
            date_format(birth_date, "DATE_FORMAT"),
            date_format(birth_date, "SHORT_DATE_FORMAT"),
        )
    }
    # Exempt only literal opaque values known to this page: the rendered
    # enrollment UUIDs (provenance-checked against the seeded rows, since
    # page 1 shows only a page-size subset), the clinic UUID in URLs, and
    # this response's CSRF tokens. Patient UUIDs are never rendered, so
    # they are not exempted: every exempted value must actually occur,
    # which also keeps the exemption list from silently growing.
    text = content.decode()
    # A csrfmiddlewaretoken value is trusted only with independent
    # provenance: it must be a well-formed masked token that unmasks to
    # this client's csrftoken cookie secret. Anything else rendered in a
    # csrf input stays page text, so a leaked birth date there still fails.
    trusted_csrf = {
        candidate
        for candidate in CSRF_TOKEN_PATTERN.findall(text)
        if len(candidate) == CSRF_TOKEN_LENGTH
        and set(candidate) <= set(CSRF_ALLOWED_CHARS)
        and _unmask_csrf_token(candidate) == csrf_secret
    }
    assert trusted_csrf
    rendered_enrollments = set(ENROLLMENT_INPUT_PATTERN.findall(text))
    assert len(enrollment_ids) == len(SEEDED)
    assert rendered_enrollments
    assert rendered_enrollments <= set(enrollment_ids)
    known_identifiers = {
        str(rbac_graph.clinic_a),
        *rendered_enrollments,
        *trusted_csrf,
    }
    assert known_identifiers
    assert not [
        identifier for identifier in known_identifiers if identifier not in text
    ]
    # An exempted value must be an opaque identifier, never a birth date:
    # otherwise a leaked date could blanket-mask itself across the page.
    assert not [
        identifier
        for identifier in known_identifiers
        if any(rendered in identifier for rendered in rendered_dates)
    ]
    header = _without_known_identifiers(text.split("<tbody")[0], known_identifiers)
    raw_header = text.split("<tbody")[0]
    assert not [year for year in birth_years if year in header]
    assert not [rendered for rendered in rendered_dates if rendered in raw_header]
    assert not [
        attributes
        for _tag, attributes in document.elements
        if any(
            year in _without_known_identifiers(value or "", known_identifiers)
            for year in birth_years
            for value in attributes.values()
        )
    ]
    assert not [
        attributes
        for _tag, attributes in document.elements
        if any(
            rendered in (value or "")
            for rendered in rendered_dates
            for value in attributes.values()
        )
    ]
    pagination = [
        item
        for item in document.tagged("nav")
        if "intake-pagination" in (item.get("class") or "").split()
    ]
    assert [item.get("aria-label") for item in pagination] == [
        gettext("Search result pages")
    ]


def _search(
    client: Client, graph: RbacGraph, data: dict[str, str], *, htmx: bool = False
) -> str:
    with runtime_role():
        response = client.post(
            patient_list_url(graph.clinic_a),
            data,
            headers={"hx-request": "true"} if htmx else {},
        )
    assert response.status_code == 200
    return response.content.decode()


def _document_part(html: str) -> list[dict[str, str | None]]:
    return [
        attributes
        for attributes in Document(html.encode()).tagged("details")
        if attributes.get("id") == "patient-search-document"
    ]


@pytest.mark.parametrize(
    ("data", "is_open"),
    [
        ({"q": "Marina"}, False),
        ({"identifier_kind": "cpf", "identifier_value": VALID_CPF}, True),
        ({"identifier_kind": "cpf", "identifier_value": ""}, True),
        ({"identifier_kind": "", "identifier_value": VALID_CPF}, True),
        ({"q": "Marina", "identifier_kind": "cpf", "identifier_value": "1"}, True),
    ],
    ids=["name-only", "document", "number-missing", "kind-missing", "conflict"],
)
@pytest.mark.parametrize("htmx", [False, True], ids=["page", "htmx"])
def test_document_search_is_open_while_it_holds_a_value_or_an_error(
    rbac_graph: RbacGraph, data: dict[str, str], *, is_open: bool, htmx: bool
) -> None:
    client, _ = receptionist_client(rbac_graph)
    sent = {"q": "", "birth_date": "", "identifier_kind": "", "identifier_value": ""}

    html = _search(client, rbac_graph, sent | data | {"page": "1"}, htmx=htmx)

    # An HTMX answer opens the part, also one that a person closed over its filter. A
    # search that does not use it leaves it as it stands.
    parts = _document_part(html)
    assert len(parts) == (is_open or not htmx)
    assert all(("open" in part) is is_open for part in parts)
    assert all(("hx-swap-oob" in part) is htmx for part in parts)
    Document(html.encode()).assert_unique_identifiers()


@pytest.mark.parametrize(
    "data",
    [
        {"identifier_value": VALID_CPF},
        {"identifier_value": "98765"},
        {"identifier_kind": "", "identifier_value": VALID_CPF},
        {"q": "Zoraide", "birth_date": "1951-07-23", "identifier_value": VALID_CPF},
        {"q": "Zoraide", "birth_date": "1951-07-23", "identifier_value": ""},
    ],
    ids=["valid", "refused", "kind-missing", "conflict", "conflict-number-missing"],
)
def test_an_answer_to_a_document_search_repeats_nothing_that_was_typed(
    rbac_graph: RbacGraph, data: dict[str, str]
) -> None:
    client, _ = receptionist_client(rbac_graph)
    sent = {"q": "", "birth_date": "", "identifier_kind": "cpf", "page": "1"}

    html = _search(client, rbac_graph, sent | data, htmx=True)

    typed = [value for value in data.values() if value]
    assert [value for value in typed if value in html] == []
    # The live controls stay on the page: the answer only says where they go.
    document = Document(html.encode())
    for control in ("id_identifier_kind", "id_identifier_value"):
        assert set(document.attributes_for(control)) == {"id", "hx-preserve"}


def test_the_next_search_takes_the_errors_of_the_document_part_away(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)
    sent = {"q": "", "identifier_kind": "cpf", "identifier_value": "1", "page": "1"}
    fields = {"id_identifier_kind_field", "id_identifier_value_field"}

    refused = _search(client, rbac_graph, sent, htmx=True)
    cleared = {"q": "Marina", "identifier_kind": "", "identifier_value": ""}
    html = _search(client, rbac_graph, sent | cleared, htmx=True)

    assert 'id="id_identifier_value_error"' in refused
    assert "field--error" in refused
    assert _document_part(html) == []
    assert fields == {
        attributes["id"]
        for attributes in Document(html.encode()).tagged("div")
        if "hx-swap-oob" in attributes
    }
    assert "_error" not in html
    assert "field--error" not in html


def test_the_blank_search_closes_the_document_part(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)
    with runtime_role():
        blank = client.get(patient_list_url(rbac_graph.clinic_a)).content.decode()

    (part,) = _document_part(blank)
    assert "open" not in part
    assert "hx-swap-oob" not in part


def _assert_row_actions(row: str, name: str, actions: list[str]) -> None:
    """The first action is a button, the others are folded in this order."""
    (more,) = MORE.findall(row)
    assert FORM_TARGET.findall(row) == actions
    assert FORM_TARGET.findall(more) == actions[1:]
    assert row.index("<form") < row.index("<details")
    (folded,) = Document(row.encode()).tagged("details")
    assert "open" not in folded
    # Each control names its patient, also the one that opens the others.
    summary = row[row.index("<summary") : row.index("</summary>")]
    assert gettext("More actions") in summary
    assert name in summary
    assert row.count(name) == 1 + 1 + len(actions)


def _desk_actions(clinic: UUID) -> list[str]:
    return [
        f"/scheduling/clinics/{clinic}/appointments/new/",
        f"/intake/clinics/{clinic}/patients/demographics/",
        f"/intake/clinics/{clinic}/contacts/",
        f"/intake/clinics/{clinic}/access/",
        f"/intake/clinics/{clinic}/questionnaires/",
        f"/intake/clinics/{clinic}/patients/timeline/",
    ]


def test_a_row_shows_booking_and_folds_the_other_actions_in_their_order(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    seed_patients(rbac_graph, receptionist.pk, rbac_graph.clinic_a, SEEDED[:1])

    html = _search(client, rbac_graph, {"q": "Marina", "page": "1"})

    (row,) = ROW.findall(html)
    _assert_row_actions(row, SEEDED[0], _desk_actions(rbac_graph.clinic_a))


def test_a_physician_at_the_desk_opens_the_record_first_for_their_own_patient(
    rbac_graph: RbacGraph,
) -> None:
    clinic = rbac_graph.clinic_a
    with owner_context(rbac_graph.organization_a):
        UserClinicRole.objects.create(
            user_id=rbac_graph.physician,
            organization_id=rbac_graph.organization_a,
            clinic_id=clinic,
            role=UserClinicRole.Role.RECEPTIONIST,
        )
    registration(rbac_graph, rbac_graph.physician, clinic)
    seed_patients(rbac_graph, rbac_graph.physician, clinic, SEEDED[:2])
    with owner_context(rbac_graph.organization_a):
        own = PatientClinicEnrollment.objects.select_related("patient").order_by(
            "created_at"
        )[0]
    care_team(rbac_graph, rbac_graph.physician, own.pk)

    html = _search(
        verified_physician_client(rbac_graph), rbac_graph, {"q": "Marina", "page": "1"}
    )

    record = f"/ehr/clinics/{clinic}/patient-workspace/"
    rows = ROW.findall(html)
    names = [name for name in SEEDED[:2] if name != own.patient.full_name]
    assert len(rows) == 2
    for row in rows:
        if own.patient.full_name in row:
            _assert_row_actions(
                row, own.patient.full_name, [record, *_desk_actions(clinic)]
            )
        else:
            _assert_row_actions(row, names[0], _desk_actions(clinic))


def test_a_row_shows_both_names_and_says_when_the_birth_date_is_missing(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    with runtime_role(), tenant_context(receptionist.pk, rbac_graph.organization_a):
        for legal, social in (("Marina Civil", "Marina Social"), ("Marina Só", "")):
            register_patient(
                clinic_id=rbac_graph.clinic_a,
                legal_name=legal,
                social_name=social,
                birth_date=None,
                idempotency_key=uuid4(),
            )

    html = _search(client, rbac_graph, {"q": "Marina", "page": "1"})

    names = [
        " ".join(re.sub(r"<[^>]+>", " ", cell).split())
        for cell in re.findall(r'<th scope="row"[^>]*>(.*?)</th>', html, re.DOTALL)
    ]
    assert sorted(names) == [
        f"Marina Social {gettext('Legal name:')} Marina Civil",
        "Marina Só",
    ]
    # The narrow list has no column headings, so it reads the label from the cell.
    label = f'data-label="{gettext("Birth date")}" data-missing'
    assert html.count(f"{label}>{gettext('Not recorded')}</td>") == len(names)


def test_each_page_has_one_submit_and_it_is_the_first(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)
    with runtime_role():
        search = client.get(patient_list_url(rbac_graph.clinic_a)).content.decode()
        create = client.get(patient_create_url(rbac_graph.clinic_a)).content.decode()

    for html, form in ((search, 'id="patient-search-form"'), (create, "hx-select=")):
        main = html[html.index("<main") : html.index("</main>")]
        assert len(SUBMIT.findall(main)) == 1
        assert main.index(form) < main.index('type="submit"')


def test_every_htmx_form_posts_to_its_own_action(rbac_graph: RbacGraph) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    names = tuple(f"Marina P{index:03d}" for index in range(30))
    seed_patients(rbac_graph, receptionist.pk, rbac_graph.clinic_a, names)
    clinic = rbac_graph.clinic_a
    with runtime_role():
        create = client.get(patient_create_url(clinic)).content
    found = _search(client, rbac_graph, {"q": "Marina", "page": "1"}).encode()

    for html, address, count in (
        (found, patient_list_url(clinic), 2),
        (create, patient_create_url(clinic), 1),
    ):
        forms = [form for form in Document(html).tagged("form") if "hx-post" in form]
        assert [(form["action"], form["hx-post"]) for form in forms] == [
            (address, address)
        ] * count


def test_a_longer_result_costs_the_same_queries_for_each_row(
    rbac_graph: RbacGraph,
) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    seed_patients(rbac_graph, receptionist.pk, rbac_graph.clinic_a, SEEDED[:3])
    counts = []
    for query in ("Nobody", SEEDED[0], "Marina"):
        with CaptureQueriesContext(connection) as captured:
            _search(client, rbac_graph, {"q": query, "page": "1"}, htmx=True)
        counts.append(len(captured))

    none, one, three = counts
    assert one - none == QUERIES_PER_ROW
    assert three - one == 2 * QUERIES_PER_ROW


def test_bound_search_errors_are_described_and_announced(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_list_url(rbac_graph.clinic_a),
            {"q": "x", "page": "1"},
        )

    document = Document(response.content)
    assert response.status_code == 200
    assert document.attributes_for("id_q")["aria-describedby"] == (
        "patient-search-help id_q_error"
    )
    assert document.attributes_for("intake-errors")["role"] == "alert"
    assert '<a href="#id_q">' in response.content.decode()
    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()
    document.assert_every_control_is_labelled()


def test_a_search_conflict_stands_beside_the_link_to_the_missing_field(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_list_url(rbac_graph.clinic_a),
            {"q": "Ana", "identifier_value": "123", "page": "1"},
        )

    content = response.content.decode()
    kind = Document(response.content).attributes_for("id_identifier_kind")
    assert kind["aria-invalid"] == "true"
    assert gettext("Search by name or by document, not both.") in content
    assert re.findall(r'<a href="#([^"]*)">', content) == ["id_identifier_kind"]


def test_empty_search_names_the_term_and_offers_registration(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_list_url(rbac_graph.clinic_a),
            {"q": "Zeferino <Sintético>", "page": "1"},
        )

    document = Document(response.content)
    content = response.content.decode()
    assert response.status_code == 200
    status = document.attributes_for("patient-results-status")
    assert status["role"] == "status"
    assert "autofocus" in status
    assert (
        gettext("No patient named \u201c%(term)s\u201d in this clinic.")
        % {"term": "Zeferino &lt;Sintético&gt;"}
        in content
    )
    assert "<Sintético>" not in content
    assert (
        gettext(
            "Try fewer letters or the CPF. Add the birth date to a name "
            "to narrow the results."
        )
        in content
    )
    assert (
        f'method="post" action="{patient_create_url(rbac_graph.clinic_a)}"' in content
    )
    assert 'name="prefill_name" value="Zeferino &lt;Sintético&gt;"' in content
    assert "<table" not in content
    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()


def test_registration_success_is_announced_once_on_the_search_screen(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)
    payload = {
        "full_name": "Helena Synthetic Feedback",
        "birth_date": "1990-05-17",
        "idempotency_key": "6f3e0a4a-2f47-4c7e-9a9b-2c8e3d1f5b10",
    }

    with runtime_role():
        created = client.post(patient_create_url(rbac_graph.clinic_a), payload)
        landing = client.get(created.headers["Location"])
        reloaded = client.get(created.headers["Location"])

    assert created.status_code == 303
    document = Document(landing.content)
    notice = document.attributes_for("intake-registered")
    assert notice["role"] == "status"
    assert gettext("Patient registered") in landing.content.decode()
    # Completion feedback carries no patient data and is consumed once.
    assert b"Helena Synthetic Feedback" not in landing.content
    assert b"1990" not in landing.content
    assert b"intake-registered" not in reloaded.content


def test_create_screen_meets_the_dom_accessibility_contract(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.get(patient_create_url(rbac_graph.clinic_a))

    document = Document(response.content)
    assert response.status_code == 200
    assert len(document.tagged("h1")) == 1
    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()
    document.assert_every_control_is_labelled()
    document.assert_every_form_is_post_with_csrf()
    assert document.attributes_for("id_full_name")["aria-describedby"] == (
        "patient-create-name-help"
    )
    assert document.attributes_for("id_birth_date")["aria-describedby"] == (
        "patient-create-birth-date-help"
    )


@pytest.mark.parametrize(
    "required", [(), DEMOGRAPHICS_FIELD_VALUES], ids=["basics", "policy"]
)
def test_registration_shows_each_field_once_under_the_heading_of_its_group(
    required: tuple[str, ...],
) -> None:
    form = PatientCreateForm(required_fields=required)
    html = render_to_string("intake/patient_create.html", {"form": form})

    groups = [
        (
            re.findall(r"<legend>\s*<h2>(.*?)</h2>\s*</legend>", group),
            re.findall(r'<(?:input|select|textarea)\b[^>]*? name="([^"]+)"', group),
        )
        for group in re.findall(r"<fieldset.*?</fieldset>", html, re.DOTALL)
    ]
    extra = [
        bound.name
        for pair in form.field_groups()
        for bound in pair
        if bound is not None
    ]
    expected = [
        (
            [gettext("Patient identity")],
            [
                "full_name",
                "birth_date",
                "social_name",
                "full_name_status",
                "birth_date_status",
            ],
        ),
        ([gettext("Documents")], ["identifier_kind", "identifier_value"]),
    ]
    if required:
        expected.append(([gettext("Demographics")], extra))
    assert groups == expected
    assert sorted(name for _, names in groups for name in names) == sorted(
        field.name for field in form.visible_fields()
    )


def test_bound_create_errors_are_described_and_announced(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_create_url(rbac_graph.clinic_a),
            {"full_name": "", "birth_date": "", "idempotency_key": ""},
        )

    document = Document(response.content)
    assert response.status_code == 200
    assert document.attributes_for("id_full_name")["aria-describedby"] == (
        "patient-create-name-help id_full_name_error"
    )
    errors = document.attributes_for("intake-errors")
    assert errors["role"] == "alert"
    assert errors["tabindex"] == "-1"
    assert "autofocus" in errors
    links = re.findall(r'<a href="#([^"]*)">', response.content.decode())
    assert "id_full_name" in links
    assert "id_idempotency_key" not in links
    document.assert_unique_identifiers()
    document.assert_descriptions_resolve()


def test_invalid_create_preserves_the_typed_name_for_retry(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_create_url(rbac_graph.clinic_a),
            {
                "full_name": "Teste Synthetic Retry",
                "birth_date": "3999-01-01",
                "idempotency_key": "6f3e0a4a-2f47-4c7e-9a9b-2c8e3d1f5b11",
            },
        )

    document = Document(response.content)
    assert response.status_code == 200
    assert document.attributes_for("id_full_name")["value"] == "Teste Synthetic Retry"
    assert document.attributes_for("id_birth_date")["value"] == "3999-01-01"
    assert document.attributes_for("intake-errors")["role"] == "alert"
    assert gettext("Enter a patient name and a valid birth date.") in (
        response.content.decode()
    )


def test_intake_stylesheet_is_self_hosted_and_discoverable() -> None:
    assert finders.find("css/clinic-os-intake.css") is not None
