"""Todo 55 pages over HTTP on real roles: urgent queue, coverage and notices.

Selectors travel in POST bodies; unknown selectors and roles without the page's
permission get the shared 403; the patient portal states only configured terms.
"""

from __future__ import annotations

from datetime import time
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.intake.patient_access import PATIENT_SESSION_KEY
from apps.tenancy.db import tenant_context
from apps.workflows.coordination_views import CONFLICT, COVERAGE_INPUT
from apps.workflows.urgent import NO_COVERAGE, set_urgent_coverage
from apps.workflows.urgent_models import UrgentConcern
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils.translation import gettext

from comms.support import manager_of
from core.test_navigation import _client_for, _get
from identity.permission_support import owner_context
from otp_test_support import fixed_otp_time
from patient_service_support import runtime_role
from workflow_view_support import writes
from workflows.coordination_support import (
    NOTICE,
    URGENT,
    clinic_b_portal,
    patient_reply,
    urgent_world,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.test.client import _MonkeyPatchedWSGIResponse

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)
OK = 200
BAD_REQUEST = 400
FORBIDDEN = 403
CONFLICTED = 409
EMPTY_QUEUE = (
    "No urgent concerns are waiting for your answer. Each message stays with the "
    "roles that were responsible when it arrived; before any coverage was published, "
    "with the clinic manager."
)


def _url(graph: RbacGraph, name: str) -> str:
    return reverse(f"workflows:{name}", args=(graph.clinic_a,))


def _post(
    client: Client, path: str, data: Mapping[str, str | list[str]]
) -> _MonkeyPatchedWSGIResponse:
    form: dict[str, str | list[str]] = {
        "csrfmiddlewaretoken": client.cookies[settings.CSRF_COOKIE_NAME].value
    }
    form.update(data)
    with runtime_role(), fixed_otp_time():
        return client.post(path, form)


def _html(response: _MonkeyPatchedWSGIResponse, status: int = OK) -> str:
    assert response.status_code == status
    return response.content.decode()


@pytest.mark.parametrize(
    "role", ["physician", "receptionist", "clinic_admin", "clinic_manager"]
)
def test_unpublished_coverage_never_promises_an_empty_queue(
    rbac_graph: RbacGraph, role: str
) -> None:
    world = urgent_world(rbac_graph, coverage=False)
    patient_reply(world, URGENT)
    client, _user = _client_for(rbac_graph, role)
    html = _html(_get(client, _url(rbac_graph, "urgent-concerns")))
    assert gettext(EMPTY_QUEUE) not in html
    assert "data-urgent-empty" not in html
    notice = gettext(
        "No urgent message coverage has been published. "
        "A clinic administrator or manager can publish it in Settings."
    )
    assert notice in html
    assert URGENT not in html
    assert ("data-urgent-concern=" in html) == (role == "clinic_manager")
    assert (_url(rbac_graph, "urgent-coverage") in html) == (
        role in {"clinic_admin", "clinic_manager"}
    )
    messages = reverse("comms:inbox", args=(rbac_graph.clinic_a,))
    assert f'href="{messages}"' in html
    assert gettext("Urgent") in _html(_get(client, messages))
    thread = _post(
        client, messages, {"action": "show", "conversation_id": str(world.conversation)}
    )
    assert gettext("Urgent") in _html(thread)
    assert URGENT in _html(thread)

    # New coverage never reassigns a concern already waiting for the manager.
    manager = manager_of(rbac_graph)
    with runtime_role(), tenant_context(manager, rbac_graph.organization_a):
        set_urgent_coverage(
            clinic_id=rbac_graph.clinic_a,
            expected_version=0,
            weekdays=(0, 1, 2, 3, 4),
            opens_at=time(8),
            closes_at=time(18),
            response_hours=4,
            responsible_roles=("physician",),
        )
    after = _html(_get(client, _url(rbac_graph, "urgent-concerns")))
    assert notice not in after
    assert URGENT not in after
    assert ("data-urgent-concern=" in after) == (role == "clinic_manager")
    assert (gettext(EMPTY_QUEUE) in after) == (role != "clinic_manager")
    assert "Nenhuma preocupação urgente aguardando." not in after


def test_urgent_queue_page_decides_by_post_body_and_never_shows_the_text(
    rbac_graph: RbacGraph,
) -> None:
    world = urgent_world(rbac_graph, roles=("nurse",))
    graph = world.graph
    patient_reply(world, URGENT)
    with owner_context(graph.organization_a):
        concern = UrgentConcern.objects.get()
    nurse, _user = _client_for(graph, "nurse")
    url = _url(graph, "urgent-concerns")
    page = _get(nurse, url)
    html = _html(page)
    assert {"private", "no-store"} <= {
        part.strip() for part in page["Cache-Control"].split(",")
    }
    assert gettext("Urgent patient message") in html
    assert str(concern.pk) in html
    assert URGENT not in html
    inbox = reverse("comms:inbox", args=(graph.clinic_a,))
    assert f'method="post" action="{inbox}"' in html
    assert f'name="conversation_id" value="{world.conversation}"' in html
    assert f"/messages/{world.conversation}/" not in html
    opened = _post(
        nurse, inbox, {"action": "show", "conversation_id": str(world.conversation)}
    )
    assert URGENT in _html(opened)
    selector = {"concern_id": str(concern.pk)}
    assert _post(nurse, url, {"action": "ack"}).status_code == FORBIDDEN
    unknown = {"action": "ack", "concern_id": str(uuid4()), "revision": "1"}
    assert _post(nurse, url, unknown).status_code == FORBIDDEN
    acked = _html(_post(nurse, url, {**selector, "action": "ack", "revision": "1"}))
    assert gettext(
        "Concern acknowledged. Reply to the patient in the conversation."
    ) in (acked)
    stale = _post(nurse, url, {**selector, "action": "ack", "revision": "1"})
    assert gettext(CONFLICT) in _html(stale, CONFLICTED)
    resolved = _post(nurse, url, {**selector, "action": "resolve", "revision": "2"})
    assert gettext("Concern resolved.") in _html(resolved)
    assert gettext(EMPTY_QUEUE) in resolved.content.decode()
    finance, _user = _client_for(graph, "finance")
    assert _get(finance, url).status_code == FORBIDDEN
    assert _post(
        finance, url, {**selector, "action": "ack", "revision": "3"}
    ).status_code == (FORBIDDEN)


def test_workflow_conversation_selection_refuses_foreign_as_unknown_without_writes(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    world = urgent_world(graph)
    _session, foreign = clinic_b_portal(graph, world.other_enrollment)
    nurse, user = _client_for(graph, "nurse")
    path = reverse("comms:inbox", args=(graph.clinic_a,))
    session = dict(nurse.session)
    with runtime_role(), tenant_context(user.pk, graph.organization_a):
        before = writes()
    baseline = _post(nurse, path, {"action": "show", "conversation_id": str(uuid4())})
    assert baseline.status_code == 404
    for action in ("show", "find_patient", "note"):
        denied = _post(
            nurse,
            path,
            {
                "action": action,
                "conversation_id": str(foreign),
                "body": "Nao deve ser registrada.",
                "q": "Sintetico Ausente",
            },
        )
        assert denied.status_code == baseline.status_code
        assert denied.content == baseline.content
        assert not denied.cookies
        assert denied.wsgi_request.session.modified is False
    assert dict(nurse.session) == session
    with runtime_role(), tenant_context(user.pk, graph.organization_a):
        assert writes() == before


def test_coverage_page_publishes_versions_and_refuses_bad_or_stale_terms(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    admin, _user = _client_for(graph, "clinic_admin")
    url = _url(graph, "urgent-coverage")
    assert gettext(NO_COVERAGE) in _html(_get(admin, url))
    terms: dict[str, str | list[str]] = {
        "action": "publish",
        "expected_version": "0",
        "weekdays": ["0", "1", "2", "3", "4"],
        "opens_at": "08:00",
        "closes_at": "18:00",
        "response_hours": "4",
        "responsible_roles": ["nurse", "physician"],
    }
    # Without the explicit action the post is the shared refusal.
    assert _post(admin, url, {**terms, "action": "save"}).status_code == FORBIDDEN
    inverted = {**terms, "opens_at": "18:00", "closes_at": "08:00"}
    assert gettext(COVERAGE_INPUT) in _html(_post(admin, url, inverted), BAD_REQUEST)
    timezone_bearing = {**terms, "opens_at": "0900Z"}
    assert gettext(COVERAGE_INPUT) in _html(
        _post(admin, url, timezone_bearing), BAD_REQUEST
    )
    unknown_role = {**terms, "responsible_roles": ["owner"]}
    assert gettext(COVERAGE_INPUT) in _html(
        _post(admin, url, unknown_role), BAD_REQUEST
    )
    published = _html(_post(admin, url, terms))
    assert gettext("Coverage published. Patients now see these hours.") in published
    assert "08:00" in published
    assert "18:00" in published
    assert gettext(CONFLICT) in _html(_post(admin, url, terms), CONFLICTED)
    physician, _user = _client_for(graph, "physician")
    assert _get(physician, url).status_code == FORBIDDEN
    assert _post(physician, url, {**terms, "expected_version": "1"}).status_code == (
        FORBIDDEN
    )


def test_release_notice_page_is_clinician_approved_and_identifier_free(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    physician, _user = _client_for(graph, "physician")
    url = _url(graph, "release-notices")
    empty = _html(_get(physician, url))
    assert (
        gettext(
            "No notice is approved yet. Results cannot be released to patients until "
            "a clinician approves one."
        )
        in empty
    )
    publish = {"action": "publish"}
    assert _post(physician, url, {"body": NOTICE}).status_code == FORBIDDEN
    refused = _html(
        _post(physician, url, {**publish, "body": "Ligue 5555-0000."}), BAD_REQUEST
    )
    assert "5555" not in refused.split("</textarea>", 1)[0].rsplit("<textarea", 1)[1]
    approved = _html(_post(physician, url, {**publish, "body": NOTICE}))
    assert gettext("Notice approved. New releases use this version.") in approved
    assert NOTICE in approved
    admin, _user = _client_for(graph, "clinic_admin")
    assert _get(admin, url).status_code == FORBIDDEN
    assert _post(admin, url, {**publish, "body": NOTICE}).status_code == FORBIDDEN


def test_patient_messages_page_states_only_the_configured_coverage(
    rbac_graph: RbacGraph,
) -> None:
    world = urgent_world(rbac_graph, coverage=False)
    client = Client()
    stored = client.session
    stored[PATIENT_SESSION_KEY] = str(world.session)
    stored.save()
    with runtime_role():
        before = client.get("/patient/messages/")
    assert gettext(NO_COVERAGE) in _html(before)
    # The graph's clinic_admin administers clinic B; clinic A needs its own admin.
    manager = manager_of(rbac_graph)
    with (
        runtime_role(),
        tenant_context(manager, rbac_graph.organization_a),
    ):
        set_urgent_coverage(
            clinic_id=rbac_graph.clinic_a,
            expected_version=0,
            weekdays=(5, 6),
            opens_at=time(9, 0),
            closes_at=time(12, 0),
            response_hours=1,
            responsible_roles=("nurse",),
        )
    with runtime_role():
        after = _html(client.get("/patient/messages/"))
        thread = _html(
            client.post(
                "/patient/messages/",
                {
                    "action": "open",
                    "conversation_id": str(world.conversation),
                    "form_owner": before.context["request"].portal_owner,
                },
            )
        )
    assert gettext(NO_COVERAGE) not in after
    for html in (after, thread):
        assert "09:00" in html
        assert "12:00" in html
        assert "192" in html
