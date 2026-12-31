from __future__ import annotations

import re
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.intake.models import PatientClinicEnrollment
from apps.tenancy.db import tenant_context
from django.utils.translation import gettext

from accessible_document import Document
from otp_test_support import runtime_role
from patient_http_support import (
    audit_event_types,
    patient_create_url,
    patient_list_url,
    receptionist_client,
)

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def test_create_get_generates_a_fresh_idempotency_key(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)

    with runtime_role():
        first = client.get(url)
        second = client.get(url)

    keys = re.compile(rb'name="idempotency_key"[^>]*value="([0-9a-f-]{36})"')
    first_key = keys.search(first.content)
    second_key = keys.search(second.content)
    assert first_key is not None
    assert second_key is not None
    assert first_key.group(1) != second_key.group(1)


def test_create_get_is_refused_outside_the_actor_clinics(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        denied_clinic = client.get(patient_create_url(rbac_graph.clinic_c))
        denied_unknown = client.get(patient_create_url(uuid4()))

    assert {denied_clinic.status_code, denied_unknown.status_code} == {404}
    assert b"idempotency_key" not in denied_clinic.content


def test_registration_retry_rechecks_owner_on_the_write(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)
    with runtime_role():
        form = client.get(url).content.decode()
        owner = form.split('data-form-owner="')[1].split('"')[0]
        token = client.get(url, headers={"X-Form-Owner": owner})
        assert token.status_code == 204
        assert token["X-CSRFToken"]
        assert "no-store" in token["Cache-Control"]
        assert not token.content
        denied = client.post(
            url,
            {"full_name": "Nome sintético", "idempotency_key": str(uuid4())},
            headers={"X-Form-Owner": "another"},
        )
    assert denied.status_code == 403
    assert not denied.content


def test_create_post_redirects_without_any_identifier_in_the_location(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)

    with runtime_role():
        response = client.post(
            url,
            {
                "full_name": "Nina Synthetic Testpatient",
                "birth_date": "1988-04-05",
                "idempotency_key": str(uuid4()),
            },
        )

    assert response.status_code == 303
    location = response.headers["Location"]
    assert location == patient_list_url(rbac_graph.clinic_a)
    assert "Nina" not in location
    assert "1988-04-05" not in location


def test_create_post_htmx_returns_204_with_hx_redirect(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_create_url(rbac_graph.clinic_a),
            {
                "full_name": "Otto Synthetic Testpatient",
                "birth_date": "1979-02-03",
                "idempotency_key": str(uuid4()),
            },
            headers={"hx-request": "true"},
        )

    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == patient_list_url(rbac_graph.clinic_a)


def test_create_post_invalid_input_returns_200_without_reflecting_it(
    rbac_graph: RbacGraph,
) -> None:
    client, _ = receptionist_client(rbac_graph)

    with runtime_role():
        response = client.post(
            patient_create_url(rbac_graph.clinic_a),
            {
                "full_name": "  ",
                "birth_date": "3999-01-01",
                "idempotency_key": str(uuid4()),
            },
        )

    assert response.status_code == 200
    assert response.headers.get("Location") is None


def test_create_post_equal_replay_is_idempotent(rbac_graph: RbacGraph) -> None:
    client, receptionist = receptionist_client(rbac_graph)
    actor = receptionist.pk
    key = str(uuid4())
    payload = {
        "full_name": "Pia Synthetic Testpatient",
        "birth_date": "1991-06-07",
        "idempotency_key": key,
    }

    with runtime_role():
        first = client.post(patient_create_url(rbac_graph.clinic_a), payload)
        second = client.post(patient_create_url(rbac_graph.clinic_a), payload)

    assert first.status_code == 303
    assert second.status_code == 303
    assert audit_event_types(rbac_graph, actor).count("intake.patient.created") == 1


@pytest.mark.parametrize(
    ("edit", "override"),
    [
        pytest.param({"birth_date": ""}, False, id="clear-date"),
        pytest.param({"birth_date": "1994-08-18"}, True, id="old-override"),
        pytest.param({"full_name": "Nome Corrigido"}, False, id="correct-name"),
    ],
)
def test_warned_registration_requires_review_after_last_match_disappears(
    rbac_graph: RbacGraph, edit: dict[str, str], override: bool
) -> None:
    client, actor = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)
    original = {"full_name": "Pessoa Sintética", "birth_date": "1994-08-17"}
    key = uuid4()
    payload = {**original, "idempotency_key": str(key)}
    with runtime_role():
        first = client.post(url, {**original, "idempotency_key": str(uuid4())})
        warning = client.post(url, payload)
    assert first.status_code == 303
    assert warning.status_code == 200
    document = Document(warning.content)
    token = document.attributes_for("duplicate-review")["value"]
    assert token
    assert original["full_name"] not in token
    edited = {**payload, **edit, "duplicate_review": token}
    if override:
        edited["confirm_duplicate"] = next(
            button["value"] or ""
            for button in document.tagged("button")
            if button.get("name") == "confirm_duplicate"
        )
    with runtime_role():
        review = client.post(url, edited)
    with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        assert not PatientClinicEnrollment.objects.filter(idempotency_key=key).exists()
    assert review.status_code == 200
    sentence = gettext("Check the changed details before registering.")
    assert sentence in review.content.decode()
    current = Document(review.content)
    assert "patient-duplicate-warning" not in current.identifiers()
    checked = current.attributes_for("duplicate-review")["value"]
    assert checked
    assert checked != token
    with runtime_role():
        confirmed = {**payload, **edit, "duplicate_review": checked}
        assert client.post(url, confirmed).status_code == 303
        assert client.post(url, confirmed).status_code == 303
    with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        enrollment = PatientClinicEnrollment.objects.get(idempotency_key=key)
        assert enrollment.patient.full_name == confirmed["full_name"]
        assert str(enrollment.patient.birth_date or "") == confirmed["birth_date"]


def test_birthday_suggestions_and_other_word_warning(rbac_graph: RbacGraph) -> None:
    client, actor = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)
    registry = patient_list_url(rbac_graph.clinic_a)
    day = "1991-04-27"
    original = "Luiza de Sá-Oliveira"
    edited = "Luisa dos Olivéira"
    key = uuid4()
    with runtime_role():
        first = client.post(
            url, {"full_name": original, "birth_date": day, "idempotency_key": uuid4()}
        )
        assert first.status_code == 303
        assert original not in client.post(registry, {"q": edited}).content.decode()
        suggestion = client.post(registry, {"q": edited, "birth_date": day})
        assert original in suggestion.content.decode()
        assert (
            gettext("No name match; these patients share the birth date.")
            in suggestion.content.decode()
        )
        warning = client.post(
            url, {"full_name": edited, "birth_date": day, "idempotency_key": key}
        )
        assert warning.status_code == 200
        assert original in warning.content.decode()
        assert "patient-duplicate-warning" in Document(warning.content).identifiers()
    with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        assert not PatientClinicEnrollment.objects.filter(idempotency_key=key).exists()


@pytest.mark.parametrize(
    ("name", "birth"),
    [
        pytest.param("Luisa de Sousa", "1991-04-27", id="particle"),
        pytest.param("Luisa dos Oliveiras", "1991-04-27", id="not-whole"),
        pytest.param("Luisa Oliveira", "1991-04-28", id="different-day"),
        pytest.param("Luisa Oliveira", "", id="absent-day"),
    ],
)
def test_other_word_warning_requires_exact_date_and_word(
    rbac_graph: RbacGraph, name: str, birth: str
) -> None:
    client, _actor = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)
    with runtime_role():
        for patient, day in (("Luiza de Oliveira", "1991-04-27"), (name, birth)):
            response = client.post(
                url,
                {"full_name": patient, "birth_date": day, "idempotency_key": uuid4()},
            )
            assert response.status_code == 303


def test_warned_registration_survives_validation_and_a_second_edit(
    rbac_graph: RbacGraph,
) -> None:
    client, actor = receptionist_client(rbac_graph)
    url = patient_create_url(rbac_graph.clinic_a)
    details = {"full_name": "Pessoa Sintética", "birth_date": "1994-08-17"}
    key = uuid4()
    with runtime_role():
        first = client.post(url, {**details, "idempotency_key": str(uuid4())})
        assert first.status_code == 303
        details.update(idempotency_key=str(key))
        for birthday in ("1994-08-17", "invalid", "", "1994-08-18"):
            details["birth_date"] = birthday
            response = client.post(url, details)
            assert response.status_code == 200
            document = Document(response.content)
            marker = document.attributes_for("duplicate-review")["value"]
            assert marker
            details["duplicate_review"] = marker
    with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        assert not PatientClinicEnrollment.objects.filter(idempotency_key=key).exists()
