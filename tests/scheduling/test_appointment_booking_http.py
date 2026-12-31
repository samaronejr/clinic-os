from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import uuid4

import pytest
from apps.core.patient_context import (
    SESSION_PREFIX,
    ContextSwitch,
    SwitchConsequence,
    register_context_switch_guard,
    unregister_context_switch_guard,
)
from apps.scheduling.appointment_forms import CONFLICTING_BOOKING_KEY_MESSAGE
from django.urls import reverse
from django.utils.translation import gettext

from otp_test_support import runtime_role
from patient_http_support import audit_event_types, receptionist_client
from scheduling.appointment_http_support import (
    APPOINTMENT_CREATED_EVENT,
    BOUNDARY_END,
    BOUNDARY_START,
    INSIDE_END,
    INSIDE_START,
    SYNTHETIC_PATIENT,
    agenda_at_url,
    appointment_create_url,
    appointment_rows,
    create_payload,
    prepare_payload,
    seed_enrollment,
)
from scheduling.availability_http_support import FUTURE_DATE, seed_block

if TYPE_CHECKING:
    from uuid import UUID

    from django.test import Client

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

SEE_OTHER: Final = 303


def _booked_clinic(graph: RbacGraph) -> tuple[Client, UUID, UUID]:
    client, receptionist = receptionist_client(graph)
    seed_block(graph, receptionist.pk, graph.clinic_a, graph.physician)
    enrollment_id = seed_enrollment(graph, receptionist.pk, graph.clinic_a)
    return client, receptionist.pk, enrollment_id


def test_prepare_never_accepts_a_safe_method_or_a_query_string(
    rbac_graph: RbacGraph,
) -> None:
    client, _actor, enrollment_id = _booked_clinic(rbac_graph)
    url = appointment_create_url(rbac_graph.clinic_a)

    with runtime_role():
        injected = client.get(f"{url}?enrollment_id={enrollment_id}&mode=prepare")
        head = client.head(url)

    assert [injected.status_code, head.status_code] == [405, 405]


class _UnsavedWork:
    """Work bound to the patient in context, such as a running capture."""

    def check(self, switch: ContextSwitch) -> SwitchConsequence:
        del switch
        return SwitchConsequence(key="synthetic", message="Synthetic unsaved work")

    def discard(self, switch: ContextSwitch) -> None:
        raise AssertionError(switch)


def test_the_booking_page_makes_its_patient_the_one_in_context(
    rbac_graph: RbacGraph,
) -> None:
    client, actor, enrollment_id = _booked_clinic(rbac_graph)
    url = appointment_create_url(rbac_graph.clinic_a)
    seen = ("scheduling.booking.viewed", "intake.demographics.viewed")

    def views() -> list[int]:
        events = audit_event_types(rbac_graph, actor)
        return [events.count(event) for event in seen]

    pin = f"{SESSION_PREFIX}{rbac_graph.clinic_a}"

    register_context_switch_guard("synthetic-work", _UnsavedWork())
    try:
        with runtime_role():
            refused = client.post(url, prepare_payload(enrollment_id))
            kept = pin in client.session
    finally:
        unregister_context_switch_guard("synthetic-work")
    # Nobody saw the page, so nothing says that she did.
    assert views() == [0, 0]
    with runtime_role():
        opened = client.post(url, prepare_payload(enrollment_id))

    # The page names her itself; the bar with her details follows on the next one.
    assert views() == [1, 0]
    assert opened.context["workspace"].patient is None
    assert SYNTHETIC_PATIENT in opened.content.decode()
    assert (refused.status_code, kept) == (409, False)
    assert b"Synthetic unsaved work" in refused.content
    assert opened.status_code == 200
    assert client.session[pin] == str(enrollment_id)
    with runtime_role():
        following = client.get(agenda_at_url(rbac_graph.clinic_a, "day", FUTURE_DATE))
    assert following.context["workspace"].patient.enrollment_id == enrollment_id
    assert views() == [1, 1]


def test_equal_replay_of_one_booking_key_creates_exactly_one_appointment(
    rbac_graph: RbacGraph,
) -> None:
    client, actor, enrollment_id = _booked_clinic(rbac_graph)
    key = uuid4()
    payload = create_payload(
        enrollment_id, rbac_graph.physician, INSIDE_START, INSIDE_END, key
    )

    with runtime_role():
        first = client.post(appointment_create_url(rbac_graph.clinic_a), payload)
        second = client.post(appointment_create_url(rbac_graph.clinic_a), payload)

    assert [first.status_code, second.status_code] == [SEE_OTHER, SEE_OTHER]
    assert len(appointment_rows(rbac_graph, actor)) == 1
    assert audit_event_types(rbac_graph, actor).count(APPOINTMENT_CREATED_EVENT) == 1


def test_retry_after_a_lost_reply_shows_one_booked_notice(
    rbac_graph: RbacGraph,
) -> None:
    """The first reply never reached the browser; the retry lands once."""
    client, _actor, enrollment_id = _booked_clinic(rbac_graph)
    payload = create_payload(
        enrollment_id, rbac_graph.physician, INSIDE_START, INSIDE_END, uuid4()
    )
    url = appointment_create_url(rbac_graph.clinic_a)

    with runtime_role():
        client.post(url, payload, headers={"hx-request": "true"})
        retried = client.post(url, payload, headers={"hx-request": "true"})
        agenda = client.get(retried.headers["HX-Redirect"])
        reloaded = client.get(retried.headers["HX-Redirect"])

    assert agenda.content.count(b'id="appointment-booked"') == 1
    assert SYNTHETIC_PATIENT in agenda.context["receipt"]
    assert SYNTHETIC_PATIENT not in retried.cookies.output()
    assert reloaded.content.count(b'id="appointment-booked"') == 0


def test_reusing_a_booking_key_for_different_input_conflicts(
    rbac_graph: RbacGraph,
) -> None:
    client, actor, enrollment_id = _booked_clinic(rbac_graph)
    key = uuid4()

    with runtime_role():
        client.post(
            appointment_create_url(rbac_graph.clinic_a),
            create_payload(
                enrollment_id, rbac_graph.physician, INSIDE_START, INSIDE_END, key
            ),
        )
        response = client.post(
            appointment_create_url(rbac_graph.clinic_a),
            create_payload(
                enrollment_id, rbac_graph.physician, BOUNDARY_START, BOUNDARY_END, key
            ),
        )

    assert response.status_code == 200
    assert str(CONFLICTING_BOOKING_KEY_MESSAGE).encode() in response.content
    assert len(appointment_rows(rbac_graph, actor)) == 1


def test_htmx_booking_redirects_without_a_document_body(
    rbac_graph: RbacGraph,
) -> None:
    client, actor, enrollment_id = _booked_clinic(rbac_graph)

    with runtime_role():
        response = client.post(
            appointment_create_url(rbac_graph.clinic_a),
            create_payload(enrollment_id, rbac_graph.physician),
            headers={"hx-request": "true"},
        )

    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == agenda_at_url(
        rbac_graph.clinic_a, "day", FUTURE_DATE
    )
    assert len(appointment_rows(rbac_graph, actor)) == 1


def test_booking_responses_are_private_and_uncacheable(
    rbac_graph: RbacGraph,
) -> None:
    client, actor, enrollment_id = _booked_clinic(rbac_graph)

    with runtime_role():
        response = client.post(
            appointment_create_url(rbac_graph.clinic_a),
            prepare_payload(enrollment_id),
        )

    cache_control = response.headers["Cache-Control"]
    for directive in ("private", "no-store", "no-cache", "must-revalidate"):
        assert directive in cache_control
    assert "HX-Request" in response.headers["Vary"]

    # A form left open past sign-out explains the refusal without exposing
    # the patient's identity or turning a retry into a second appointment.
    client.cookies.clear()
    payload = create_payload(
        enrollment_id, rbac_graph.physician, INSIDE_START, INSIDE_END, uuid4()
    )
    for route in ("appointment-create", "reception", "agenda-grid-action"):
        url = reverse(f"scheduling:{route}", args=(rbac_graph.clinic_a,))
        with runtime_role():
            denied = client.post(url, payload)
        assert denied.status_code == 403
        assert (
            gettext("Could not send. Your session ended or your access changed.")
            in denied.content.decode()
        )
        assert str(enrollment_id) not in denied.content.decode()
    assert not appointment_rows(rbac_graph, actor)
