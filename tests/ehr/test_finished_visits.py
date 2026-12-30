"""A completed appointment leads to one existing, assigned, audited note."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.audit.models import AuditEvent
from apps.ehr.models import ClinicalDocumentVersion
from apps.scheduling.services import complete, start
from apps.tenancy.db import tenant_context
from apps.workflows import today
from django.utils.translation import gettext

from auth.stepup_test_support import verified_request
from core.test_navigation import _client_for, _get
from patient_service_support import runtime_role
from renewal.test_encounters import CONTENT, physician_client, seed, setup_context
from renewal.test_retention import finalized

if TYPE_CHECKING:
    from uuid import UUID

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def record(rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch) -> UUID:
    graph = rbac_graph
    appointment, template = seed(graph)
    request = verified_request(graph.physician)
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        version = finalized(graph, appointment, template, request)
        for step in (start, complete):
            appointment = step(
                clinic_id=graph.clinic_a,
                appointment_id=appointment.pk,
                expected_revision=appointment.revision,
                command_id=uuid4(),
            )
        encounter = version.document.encounter_id
    monkeypatch.setattr(today, "utc_now", lambda: datetime(2035, 6, 2, 12, tzinfo=UTC))
    return encounter


def _paths(clinic: UUID) -> tuple[str, ...]:
    base = f"/scheduling/clinics/{clinic}/agenda"
    return (
        f"{base}/day/2035-06-02/1/",
        f"{base}/grid/2035-06-02/",
        f"{base}/board/list/2035-06-02/",
    )


def test_patient_week_keeps_its_name_and_date(
    rbac_graph: RbacGraph, record: UUID
) -> None:
    path = f"/scheduling/clinics/{rbac_graph.clinic_a}/my-patients/"
    with physician_client(rbac_graph) as client:
        month_later = client.get(path, {"day": "2035-07-03"}).content.decode()
        hint = gettext("To see earlier patients, use Previous week or Month.")
        assert hint in month_later
        assert f'href="{path}?day=2035-06-26&amp;page=1"' in month_later
        assert 'id="patients-day" name="day" type="date"' in month_later
        earlier = client.get(path, {"day": "2035-06-02"}).content.decode()
        assert f'name="encounter_id" value="{record}"' in earlier
        assert f'hx-get="{path}?day=2035-06-02&amp;page=1"' in earlier
        assert f'href="{path}?day=2035-06-09&amp;page=1"' in earlier
        for html in (month_later, earlier):
            assert f'<h1 id="agenda-title">{gettext("My patients")}</h1>' in html
            assert 'data-module="patients" aria-current="page"' in html
        for bad in ({"page": "x"}, {"day": "9999-12-31"}, {"day": "invalid"}):
            assert b'id="agenda-error"' in client.get(path, bad).content


def test_completed_visit_opens_once(rbac_graph: RbacGraph, record: UUID) -> None:
    clinic = rbac_graph.clinic_a
    viewed = AuditEvent.objects.filter(event_type="ehr.record.viewed")
    with setup_context(rbac_graph.organization_a):
        before = viewed.count()
    with physician_client(rbac_graph) as client:
        for path in (*_paths(clinic), f"/clinics/{clinic}/today/"):
            page = client.get(path)
            assert page.status_code == 200
            html = page.content.decode()
            assert gettext("View encounter") in html
            assert f'name="encounter_id" value="{record}"' in html
            assert CONTENT["subjective"] not in html
        # A previously selected version must not cause a second audited
        # read on a later direct show.
        with tenant_context(rbac_graph.physician, rbac_graph.organization_a):
            version = ClinicalDocumentVersion.objects.get(document__encounter_id=record)
        session = client.session
        session[f"ehr.review.{clinic}"] = str(version.pk)
        session.save()
        opened = client.post(
            f"/ehr/clinics/{clinic}/encounter/",
            {"action": "show", "encounter_id": str(record)},
        )
        assert opened.status_code == 200
        assert CONTENT["subjective"] in opened.content.decode()
    with setup_context(rbac_graph.organization_a):
        assert viewed.count() == before + 1


@pytest.mark.parametrize("role", ["physician", "receptionist", "clinic_admin", "owner"])
def test_other_staff_never_get_the_record_selector(
    rbac_graph: RbacGraph, record: UUID, role: str
) -> None:
    client, _user = _client_for(rbac_graph, role)
    clinic = rbac_graph.clinic_a
    for path in (*_paths(clinic), f"/clinics/{clinic}/today/"):
        response = _get(client, path)
        assert response.status_code == (
            403 if path.endswith("/today/") and role != "physician" else 200
        )
        assert str(record) not in response.content.decode()
        assert b"data-view-visit" not in response.content
