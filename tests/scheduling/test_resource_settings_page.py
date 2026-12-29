"""Scheduling settings: what is in use shows before a form is opened."""

from __future__ import annotations

import re
from datetime import date, time
from typing import TYPE_CHECKING

import pytest
from apps.scheduling.resource_services import (
    ClosureInput,
    ResourceInput,
    ServiceInput,
    TemplateInput,
    create_closure,
    create_resource,
    create_service_type,
    create_template,
    retire_definition,
)
from apps.tenancy.db import tenant_context
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.translation import gettext

from patient_http_support import receptionist_client
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)
# As many as before the forms were closed.
SETTINGS_QUERIES = 50


def _panels(html: str) -> dict[str, tuple[bool, str, str]]:
    """Map each panel to whether it is open, what is set now and its body."""
    return {
        name: (" open" in attributes, " ".join(now.split()), body)
        for attributes, name, now, body in re.findall(
            r'<details class="panel[^"]*"([^>]*)>\s*<summary>.*?<h3 id="(\w+)-title">'
            r'.*?<span class="settings-now">(.*?)</span></summary>'
            r"(.*?data-resource-form=.*?</form>)",
            html,
            re.DOTALL,
        )
    }


def test_each_closed_form_counts_what_is_in_use(rbac_graph: RbacGraph) -> None:
    client, actor = receptionist_client(rbac_graph)
    clinic_id = rbac_graph.clinic_a
    url = f"/scheduling/clinics/{clinic_id}/settings/"
    with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        rooms = [
            create_resource(
                clinic_id=clinic_id, content=ResourceInput(name=name, kind="room")
            )
            for name in ("Sala 1", "Sala 2")
        ]
        service = create_service_type(
            clinic_id=clinic_id,
            content=ServiceInput(
                name="Retorno", duration_min=30, buffer_before=0, buffer_after=0
            ),
        )
        first, _second = [
            create_template(
                clinic_id=clinic_id,
                content=TemplateInput(
                    resource_id=room.pk,
                    weekdays=(5,),
                    start_local=time(8),
                    end_local=time(12),
                    valid_from=date(2035, 6, 2),
                    valid_to=date(2035, 6, 2),
                ),
            )
            for room in rooms
        ]
        create_closure(
            clinic_id=clinic_id,
            content=ClosureInput(
                start_local="2035-06-02T08:00",
                end_local="2035-06-02T12:00",
                reason="holiday",
            ),
        )
        retire_definition(clinic_id=clinic_id, kind="service", record_id=service.pk)
        retire_definition(clinic_id=clinic_id, kind="template", record_id=first.pk)
    with runtime_role(), CaptureQueriesContext(connection) as captured:
        page = client.get(url).content.decode()
    assert len(captured) == SETTINGS_QUERIES
    panels = _panels(page)
    assert {name: panel[:2] for name, panel in panels.items()} == {
        "resource": (False, "2 publicados"),
        "service": (False, "0 publicado"),
        "template": (False, "1 publicado"),
        "closure": (False, "Feriados: 1 · Ausências: 0"),
        "generate": (False, ""),
    }
    # A retired definition keeps its record in a closed part of its own kind.
    in_use, _, retired = panels["template"][2].partition(f"{gettext('Retired')} (1)")
    assert in_use.count('data-definition-kind="template" data-active="true"') == 1
    assert in_use.count('value="retire"') == 1
    kept, _, _form = retired.partition("data-resource-form")
    assert kept.count('data-definition-kind="template" data-active="false"') == 1
    assert 'value="retire"' not in kept


def test_a_refused_definition_is_the_only_open_one(rbac_graph: RbacGraph) -> None:
    client, _ = receptionist_client(rbac_graph)
    url = f"/scheduling/clinics/{rbac_graph.clinic_a}/settings/"
    with runtime_role():
        response = client.post(
            url,
            {
                "action": "resource",
                "resource-name": "Sala digitada",
                "resource-kind": "room",
                "resource-capacity": "0",
            },
        )
    assert response.status_code == 400
    panels = _panels(response.content.decode())
    assert [name for name, panel in panels.items() if panel[0]] == ["resource"]
    # Nothing was ever published here: the lines count it in the same words.
    assert {name: panel[1] for name, panel in panels.items()} == {
        "resource": "0 publicado",
        "service": "0 publicado",
        "template": "0 publicado",
        "closure": "Feriados: 0 · Ausências: 0",
        "generate": "",
    }
    body = panels["resource"][2]
    assert re.findall(r'<a href="#([^"]+)">', body) == ["id_resource-capacity"]
    assert 'value="Sala digitada"' in body
