"""Regression receipts for the todo-13 independent gate blockers."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta
from difflib import unified_diff
from itertools import chain
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.audit.models import AuditEvent
from apps.core import patient_context
from apps.core.navigation import DESTINATIONS, destination_url
from apps.core.patient_context import DEMOGRAPHICS_READ, SESSION_PREFIX
from apps.identity.models import (
    Clinic,
    ProfessionalRegistration,
    RoleGrant,
    SavedView,
    UserClinicRole,
)
from apps.identity.permissions import BUNDLES_V1, PROFESSIONAL_PERMISSIONS_V1
from apps.identity.saved_views import archive_saved_view, save_view
from apps.intake.models import PatientClinicEnrollment
from apps.tenancy.db import tenant_context
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from core.test_navigation import (
    PATIENT,
    RUN,
    VISIBLE_ID,
    _api,
    _client_for,
    _get,
    _main,
    _patient_token,
    _post,
    _reauthenticate,
)
from identity.permission_support import owner_context
from otp_test_support import runtime_role
from patient_http_support import seed_patients
from renewal.test_clinical_history import begin

if TYPE_CHECKING:
    from uuid import UUID

    from apps.core.navigation import Destination
    from apps.identity.models import User
    from django.http import HttpRequest
    from django.test import Client
    from django.test.client import _MonkeyPatchedWSGIResponse

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

# Discover the delivered destinations and every stored role from live registries.
PLACES = tuple(chain.from_iterable(d.section() for d in DESTINATIONS))


def _representative_route_cases() -> list[tuple[Destination, str, tuple[str, ...]]]:
    """One authorized role per destination, with all required permissions revoked."""
    cases: list[tuple[Destination, str, tuple[str, ...]]] = []
    for place in PLACES:
        if not place.clinic_scoped or not place.permission:
            continue
        for role in UserClinicRole.Role.values:
            if place.route_roles is not None and role not in place.route_roles:
                continue
            granted = sorted(set(place.permission) & BUNDLES_V1[role])
            if granted:
                cases.append((place, role, tuple(granted)))
                break
    return cases


ROUTE_CASES = _representative_route_cases()


def remove_permission(graph: RbacGraph, role: str, permission: str) -> None:
    with owner_context(graph.organization_a):
        RoleGrant.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            role=role,
            permission=permission,
            valid_from=timezone.now() - timedelta(minutes=1),
        )


def register_professional(
    graph: RbacGraph, user: User, role: str, permissions: tuple[str, ...]
) -> None:
    """Register a clinical actor whose place needs a professional permission.

    A bundle alone never grants one: has_permission also needs the actor's
    current regular registration in the clinic.
    """
    if not set(permissions) & PROFESSIONAL_PERMISSIONS_V1:
        return
    now = timezone.now()
    with owner_context(graph.organization_a):
        ProfessionalRegistration.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            user_id=user.pk,
            role=role,
            council={"physician": "CRM", "nurse": "COREN"}.get(role, "CREFITO"),
            number=f"SYNTHETIC-BOUNDARY-{uuid4().hex}",
            jurisdiction=Clinic.objects.get(pk=graph.clinic_a).crm_uf,
            specialty="Synthetic boundary fixture",
            status="regular",
            valid_from=now - timedelta(days=1),
            valid_to=now + timedelta(days=1),
        )


def _normalized_denial(
    response: _MonkeyPatchedWSGIResponse,
) -> tuple[bytes, dict[str, str]]:
    """Normalize only X-Request-ID, the CSRF form token and CSP nonces.

    Paths, clinic identifiers and every other body/header byte remain intact.
    """
    body = response.content
    headers = dict(response.headers.items())
    # Django stores Set-Cookie separately from response.headers.
    if response.cookies:
        headers["Set-Cookie"] = response.cookies.output()
    # X-Request-ID is generated per request; preserve the header's presence.
    if request_id := headers.get("X-Request-ID"):
        body = body.replace(request_id.encode(), b"REQUEST_ID")
        headers["X-Request-ID"] = "REQUEST_ID"
    # Django masks each csrfmiddlewaretoken form value independently.
    body = re.sub(
        rb'(name="csrfmiddlewaretoken" value=")[A-Za-z0-9]+(")',
        rb"\1CSRF_TOKEN\2",
        body,
    )
    # Normalize only nonce values declared by a CSP header, if any.
    for name in ("Content-Security-Policy", "Content-Security-Policy-Report-Only"):
        if name in headers:
            for nonce in re.findall(r"'nonce-([^']+)'", headers[name]):
                body = body.replace(nonce.encode(), b"CSP_NONCE")
            headers[name] = re.sub(r"'nonce-[^']+'", "'nonce-CSP_NONCE'", headers[name])
    return body, headers


def _pin_patient(client: Client, graph: RbacGraph, user: User, role: str) -> None:
    if role == UserClinicRole.Role.PHYSICIAN:
        # Physicians cannot use the manager-only patient search/create path.
        # An assigned clinical record binds their patient through real HTTP.
        encounter = begin(replace(graph, physician=user.pk))
        with owner_context(graph.organization_a):
            name = str(encounter.patient.full_name)
        search = _api(client, {"q": name, "clinic_id": str(graph.clinic_a)})
        assert search.status_code == 200
        assert all(row["kind"] != "patient" for row in search.json())
        response = _post(
            client,
            reverse("ehr:encounter", kwargs={"clinic_id": graph.clinic_a}),
            {"action": "show", "encounter_id": str(encounter.pk)},
        )
        assert response.status_code == 200
    elif role in {
        UserClinicRole.Role.NURSE,
        UserClinicRole.Role.ALLIED_PROFESSIONAL,
        UserClinicRole.Role.SCHEDULER,
        UserClinicRole.Role.CLINIC_MANAGER,
    }:
        # These roles can read demographics, not create patients or use the
        # legacy manager palette search. Pin through their real authorized read.
        seed_patients(graph, graph.shared_user, graph.clinic_a, (PATIENT,))
        with owner_context(graph.organization_a):
            enrollment_id = next(
                row.pk
                for row in PatientClinicEnrollment.objects.filter(
                    clinic_id=graph.clinic_a
                ).select_related("patient")
                if row.patient.full_name == PATIENT
            )
        response = _post(
            client,
            reverse(
                "intake:patient-demographics", kwargs={"clinic_id": graph.clinic_a}
            ),
            {"action": "manage", "enrollment_id": str(enrollment_id)},
        )
        assert response.status_code == 200
    else:
        seed_patients(graph, user.pk, graph.clinic_a, (PATIENT,))
        response = _post(client, RUN, {"token": _patient_token(client, graph)})
        assert response.status_code == 302
    assert f"{SESSION_PREFIX}{graph.clinic_a}" in client.session


def _restore_session(client: Client, state: dict[str, object]) -> None:
    session = client.session
    session.clear()
    session.update(state)
    session.save()


def _assert_identical_denials(
    actual: _MonkeyPatchedWSGIResponse,
    denied: _MonkeyPatchedWSGIResponse,
    *,
    pinned: bool,
) -> None:
    assert actual.status_code in (403, 404)
    assert actual.status_code == denied.status_code
    assert _main(actual) == _main(denied)
    actual_body, actual_headers = _normalized_denial(actual)
    denied_body, denied_headers = _normalized_denial(denied)
    assert actual_body == denied_body, "\n".join(
        unified_diff(
            actual_body.decode().splitlines(),
            denied_body.decode().splitlines(),
            fromfile="permission-denied",
            tofile="unknown-or-foreign",
        )
    )
    # Compare every value, but never print session-cookie secrets on failure.
    headers_equal = actual_headers == denied_headers
    assert headers_equal, (pinned, actual_headers.keys() ^ denied_headers.keys())


def _opens_without_ids(client: Client, url: str, place: Destination) -> None:
    """Names and words only, at every destination a role opens."""
    opened = _get(client, url)
    assert opened.status_code == 200
    # Governance prints directory ids on purpose, to match them elsewhere.
    if place.url_name != "identity:governance":
        assert VISIBLE_ID.search(strip_tags(opened.text)) is None


@pytest.mark.parametrize(("place", "role", "removed"), ROUTE_CASES)
def test_every_destination_enforces_its_permission_over_http(
    rbac_graph: RbacGraph,
    monkeypatch: pytest.MonkeyPatch,
    place: Destination,
    role: str,
    removed: tuple[str, ...],
) -> None:
    # The date badge must not change across a midnight boundary; authority is real.
    monkeypatch.setattr(
        "apps.core.navigation.clinic_local_today", lambda _zone: "2033-05-18"
    )
    # Freeze cookie expiry generation, not its value in the compared headers.
    monkeypatch.setattr(
        "django.http.response.time", SimpleNamespace(time=lambda: 2_000_000_000)
    )
    client, user = _client_for(rbac_graph, role)
    register_professional(rbac_graph, user, role, place.permission)
    url = destination_url(place, rbac_graph.clinic_a)
    _opens_without_ids(client, url, place)
    states = [dict(client.session)]
    if DEMOGRAPHICS_READ in BUNDLES_V1[role]:
        _pin_patient(client, rbac_graph, user, role)
        pinned = _get(client, url)
        assert pinned.status_code == 200
        if place.url_name == "intake:patient-list":
            # The registry hides the pin, but the denial below must still
            # exercise a session with a live, authorized patient selection.
            assert b"data-patient-banner" not in pinned.content
            assert PATIENT.encode() not in pinned.content
            agenda = reverse(
                "scheduling:agenda", kwargs={"clinic_id": rbac_graph.clinic_a}
            )
            pinned = _get(client, agenda)
            assert PATIENT.encode() in pinned.content
        assert b"data-patient-banner" in pinned.content
        states.append(dict(client.session))
    permissions = set(place.permission) & BUNDLES_V1[role]
    for permission in removed:
        remove_permission(rbac_graph, role, permission)
    if removed:
        fresh = _reauthenticate(client, user.pk, role)
        for state in states:
            presentation = {
                key: value
                for key, value in state.items()
                if key == "active_clinic_id" or key.startswith(("workspace.", "ehr."))
            }
            state.clear()
            state.update(fresh)
            state.update(presentation)
    # Reuse each presentation state with current, freshly authenticated authority.
    for state in states:
        if permissions - set(removed):
            _restore_session(client, state)
            actual = _get(client, url)
            assert actual.status_code == 200
            for attribute in ("data-command-next", "data-combobox-context"):
                assert f'{attribute}="{url}"' in actual.content.decode()
            continue
        for clinic_id in (uuid4(), rbac_graph.clinic_b):
            # Unknown and same-org without membership destinations.
            other_url = destination_url(place, clinic_id)
            _restore_session(client, state)
            actual = _get(client, url)
            denied = _get(client, other_url)
            _assert_identical_denials(
                actual,
                denied,
                pinned=f"{SESSION_PREFIX}{rbac_graph.clinic_a}" in state,
            )
            session_unchanged = dict(client.session) == state
            assert session_unchanged


def test_revoked_patient_cannot_be_reopened_or_repinned(rbac_graph: RbacGraph) -> None:
    graph = rbac_graph
    client, user = _client_for(graph, "receptionist")
    seed_patients(graph, user.pk, graph.clinic_a, (PATIENT,))
    agenda = f"/scheduling/clinics/{graph.clinic_a}/agenda/"
    _get(client, agenda)
    _post(client, RUN, {"token": _patient_token(client, graph), "next": agenda})
    key = f"workspace.patient.{graph.clinic_a}"
    enrollment = client.session[key]
    remove_permission(graph, "receptionist", "demographics.read")
    _reauthenticate(client, user.pk, "receptionist")
    response = _post(
        client,
        f"/intake/clinics/{graph.clinic_a}/contacts/",
        {"action": "manage", "enrollment_id": enrollment},
    )
    assert response.status_code == 404
    assert PATIENT.encode() not in response.content
    assert b"data-patient-banner" not in response.content
    assert client.session[key] == enrollment
    authorized = _get(client, agenda)
    assert authorized.status_code == 200
    assert PATIENT.encode() not in authorized.content
    assert b"data-patient-banner" not in authorized.content
    assert key not in client.session


@pytest.mark.parametrize("route", ["scheduling:reminders", "scheduling:waitlist"])
def test_agenda_subroutes_honor_revoked_read_permission(
    rbac_graph: RbacGraph, route: str
) -> None:
    client, user = _client_for(rbac_graph, "receptionist")
    own = reverse(route, kwargs={"clinic_id": rbac_graph.clinic_a})
    assert _get(client, own).status_code == 200
    remove_permission(rbac_graph, "receptionist", "appointment.read")
    _reauthenticate(client, user.pk, "receptionist")
    denied = _get(client, own)
    assert denied.status_code == 404
    for clinic in (uuid4(), rbac_graph.clinic_b, rbac_graph.clinic_c):
        unknown = _get(client, reverse(route, kwargs={"clinic_id": clinic}))
        _assert_identical_denials(denied, unknown, pinned=False)


def test_other_clinic_never_resolves_or_serves_a_revoked_pin(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = rbac_graph
    client, user = _client_for(graph, "receptionist")
    agenda_a = f"/scheduling/clinics/{graph.clinic_a}/agenda/"
    assert _get(client, agenda_a).status_code == 200
    _pin_patient(client, graph, user, "receptionist")
    key = f"{SESSION_PREFIX}{graph.clinic_a}"
    pinned = client.session[key]
    with owner_context(graph.organization_a):
        UserClinicRole.objects.create(
            user_id=user.pk,
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_b,
            role=UserClinicRole.Role.RECEPTIONIST,
        )
    remove_permission(graph, "receptionist", DEMOGRAPHICS_READ)
    _reauthenticate(client, user.pk, "receptionist")
    refused = _get(client, f"/intake/clinics/{graph.clinic_a}/patients/")
    assert refused.status_code == 404
    assert PATIENT.encode() not in refused.content
    assert client.session[key] == pinned
    resolved: list[UUID] = []
    current = patient_context.current_patient

    def observe(request: HttpRequest, clinic_id: UUID) -> UUID | None:
        resolved.append(clinic_id)
        assert clinic_id == graph.clinic_b
        return current(request, clinic_id)

    with monkeypatch.context() as patch:
        patch.setattr(patient_context, "current_patient", observe)
        other = _get(client, f"/scheduling/clinics/{graph.clinic_b}/agenda/")
        assert other.status_code == 200
        assert PATIENT.encode() not in other.content
        assert pinned.encode() not in other.content
        assert b"data-patient-banner" not in other.content
        assert set(resolved) == {graph.clinic_b}
        results = _api(client, {"q": PATIENT, "clinic_id": str(graph.clinic_b)})
        assert results.status_code == 200
        assert results.json() == []
        assert client.session[key] == pinned
    authorized = _get(client, agenda_a)
    assert authorized.status_code == 200
    assert PATIENT.encode() not in authorized.content
    assert b"data-patient-banner" not in authorized.content
    assert key not in client.session


def test_palette_uses_the_typed_ui_endpoint(rbac_graph: RbacGraph) -> None:
    client, _ = _client_for(rbac_graph, "receptionist")
    html = _get(client, "/auth/protected/").content.decode()
    assert 'data-combobox-endpoint="/api/ui/v1/command/search/"' in html


def test_saved_view_transitions_append_metadata_only_events(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    _, user = _client_for(graph, "receptionist")
    with runtime_role(), tenant_context(user.pk, graph.organization_a):
        record = save_view(
            clinic_id=graph.clinic_a, destination="agenda", params={"view": "week"}
        )
        assert (
            save_view(
                clinic_id=graph.clinic_a, destination="agenda", params={"view": "week"}
            ).id
            == record.id
        )
        archive_saved_view(clinic_id=graph.clinic_a, view_id=record.id)
    with owner_context(graph.organization_a):
        events = list(
            AuditEvent.objects.filter(
                event_type__startswith="identity.saved_view."
            ).order_by("seq")
        )
    assert [event.event_type for event in events] == [
        "identity.saved_view.created",
        "identity.saved_view.archived",
    ]
    for event in events:
        assert set(event.payload) <= {
            "clinic_id",
            "http_method",
            "http_status",
            "object_verb",
            "reason_code",
            "request_id",
        }
        assert event.affected_record_id == str(record.id)


@pytest.mark.parametrize("action", ["create", "archive"])
def test_failed_audit_rolls_back_saved_view_transition(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    graph = rbac_graph
    _, user = _client_for(graph, "receptionist")
    with runtime_role(), tenant_context(user.pk, graph.organization_a):
        existing = save_view(clinic_id=graph.clinic_a, destination="agenda", params={})

        def fail_audit(*args: object, **kwargs: object) -> None:
            message = "synthetic audit refusal"
            raise RuntimeError(message)

        monkeypatch.setattr("apps.identity.saved_views.record_phase1_event", fail_audit)
        if action == "create":
            with pytest.raises(RuntimeError, match="synthetic audit refusal"):
                save_view(
                    clinic_id=graph.clinic_a,
                    destination="agenda",
                    params={"view": "week"},
                )
        else:
            with pytest.raises(RuntimeError, match="synthetic audit refusal"):
                archive_saved_view(clinic_id=graph.clinic_a, view_id=existing.id)
        assert SavedView.objects.count() == 1
        assert SavedView.objects.get(pk=existing.id).archived_at is None


def test_runtime_cannot_resurrect_an_archived_saved_view(rbac_graph: RbacGraph) -> None:
    graph = rbac_graph
    _, user = _client_for(graph, "receptionist")
    with runtime_role(), tenant_context(user.pk, graph.organization_a):
        record = save_view(clinic_id=graph.clinic_a, destination="agenda", params={})
        archive_saved_view(clinic_id=graph.clinic_a, view_id=record.id)
        with (
            pytest.raises(DatabaseError),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                "UPDATE clinic_app.identity_savedview SET archived_at = NULL "
                "WHERE id = %s",
                [record.id],
            )
        assert SavedView.objects.get(pk=record.id).archived_at is not None
