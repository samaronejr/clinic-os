"""Workspace Results, Plans and Messages read through their owning apps' rules.

Each section is delivered to an actor the owning app lets read it, with that
patient's own rows only; a section the actor may not open is absent from the
tab row and the phone picker, and a direct request is the same denial as an
unknown section. Units print as symbols while stored values stay unchanged.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from apps.comms.inbox_models import Conversation
from apps.ehr.models import ClinicalDocumentVersion, Observation
from apps.ehr.services import create_draft, open_unscheduled_encounter
from apps.identity.models import (
    CareTeamMembership,
    ProfessionalRegistration,
    User,
    UserClinicRole,
)
from apps.identity.scope_provisioning import narrow_role
from apps.intake.models import PatientClinicEnrollment
from apps.orders.services import place_order
from apps.orders.values import IdentityEvidence
from apps.workflows.care import services as care
from apps.workflows.care.models import CarePlan
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from comms.support import inbox_account
from ehr.longitudinal_support import chart_world, finalized
from ehr.test_addenda import signed_in
from ehr.test_autosave import as_actor
from identity.permission_support import owner_context, permission_actor
from orders.support import LabWorld, World, laboratory
from rbac_fixtures import RBAC_RAW_CREDENTIAL
from workflows.permission_support import permission_actor as workflow_actor
from workflows.test_careplans import acting, return_in

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.test import Client
    from django.test.client import _MonkeyPatchedWSGIResponse as Response
    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)
SECTIONS = ("results", "plans", "messages")
EMPTY = {
    "results": "No result is filed for this patient yet.",
    "plans": "No care plan for this patient. A plan starts from a finalized note.",
    "messages": "No conversation with this patient. A conversation starts in "
    "Messages with a verified contact.",
}
MARKER = {
    "results": "data-workspace-result",
    "plans": "data-workspace-plan",
    "messages": 'name="conversation_id"',
}


@dataclass(frozen=True, slots=True)
class Populated:
    own: UUID
    other: UUID
    colleague: UUID
    conversation: UUID
    other_conversation: UUID


def _workflow_v2(graph: RbacGraph, user: UUID) -> None:
    """Move the actor's clinic-A membership to workflow bundle v2 (tasks.view)."""
    with owner_context(graph.organization_a):
        UserClinicRole.objects.filter(
            organization_id=graph.organization_a, clinic_id=graph.clinic_a, user_id=user
        ).update(workflow_bundle_version=2)


def _conversation(graph: RbacGraph, account: UUID, enrollment: UUID) -> UUID:
    with owner_context(graph.organization_a):
        return Conversation.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            provider_account_id=account,
            channel="whatsapp",
            purpose="care",
            enrollment_id=enrollment,
            contact_fingerprint=uuid4().hex + uuid4().hex,
            contact_address="+5511999990777",
            last_activity_at=timezone.now(),
        ).pk


def _other_result(
    lab: LabWorld, graph: RbacGraph, actor: UUID, enrollment: UUID
) -> None:
    with owner_context(graph.organization_a):
        patient = PatientClinicEnrollment.objects.get(pk=enrollment).patient
        identity = IdentityEvidence(
            birth_date=patient.birth_date, name=patient.full_name
        )
    with as_actor(graph, actor):
        order = place_order(
            clinic_id=graph.clinic_a,
            enrollment_id=enrollment,
            exam_codes=("cbc",),
            command_id=uuid4(),
            lab_account_id=lab.account,
        )
    other = LabWorld(
        World(order, identity, enrollment), lab.account, lab.key, lab.principal
    )
    assert other.receive(other.body()) is not None


def _populated(graph: RbacGraph, settings: SettingsWrapper) -> Populated:
    """Own patient: result, plan and conversation; another: result, conversation."""
    lab = laboratory(graph, settings)
    own = lab.world.enrollment
    assert lab.receive(lab.body()) is not None
    with owner_context(graph.organization_a):
        draft = ClinicalDocumentVersion.objects.get(
            document__encounter__clinic_id=graph.clinic_a,
            document__encounter__patient_id=PatientClinicEnrollment.objects.get(
                pk=own
            ).patient_id,
        )
    version = finalized(graph, draft)
    # Care plans are created and read on workflow bundle v2 (tasks.*).
    _workflow_v2(graph, graph.physician)
    with acting(graph, version.author_id):
        care.create_care_plan_from_version(
            clinic_id=graph.clinic_a,
            version_id=version.pk,
            actions=(return_in(6),),
            idempotency_key=uuid4(),
        )
    colleague, other = workflow_actor(graph, "physician")
    assert other != own
    # The viewer may also read the other patient (care team), so RLS alone
    # would admit both plans: only the reader's enrollment filter separates them.
    with owner_context(graph.organization_a):
        CareTeamMembership.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            patient_enrollment_id=other,
            user_id=graph.physician,
            role="physician",
            valid_from=timezone.now() - timedelta(days=1),
            valid_to=timezone.now() + timedelta(days=1),
        )
    _other_result(lab, graph, colleague, other)
    # The other patient's own finalized note and plan: a walk-in by their
    # physician on the same template, so no scheduling slot is reused.
    with as_actor(graph, colleague):
        encounter = open_unscheduled_encounter(
            clinic_id=graph.clinic_a, enrollment_id=other, reason="walk_in"
        )
        other_draft = create_draft(
            clinic_id=graph.clinic_a,
            encounter_id=encounter.pk,
            template_id=draft.template_id,
        )
    other_version = finalized(graph, other_draft)
    with acting(graph, colleague):
        care.create_care_plan_from_version(
            clinic_id=graph.clinic_a,
            version_id=other_version.pk,
            actions=(return_in(8),),
            idempotency_key=uuid4(),
        )
    account = inbox_account(graph, settings).account
    return Populated(
        own,
        other,
        colleague,
        _conversation(graph, account, own),
        _conversation(graph, account, other),
    )


@contextmanager
def _narrowed(graph: RbacGraph, owner: UUID, permission: str) -> Iterator[None]:
    """Subtract a physician permission in clinic A from now on, as the owner."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [str(graph.organization_a)],
        )
        cursor.execute("SET LOCAL ROLE clinic_owner")
        cursor.execute(
            "SELECT statement_timestamp() - interval '1 second' "
            "FROM set_config('app.current_user_id', %s, true)",
            [str(owner)],
        )
        row = cursor.fetchone()
        assert row is not None
        narrow_role(
            clinic_id=graph.clinic_a,
            role="physician",
            permission=permission,
            valid_from=row[0],
        )
    yield


def _url(graph: RbacGraph, clinic: UUID | None = None) -> str:
    return reverse(
        "ehr:patient-workspace", kwargs={"clinic_id": clinic or graph.clinic_a}
    )


def _open(
    client: Client, url: str, enrollment: UUID, tab: str = "overview"
) -> Response:
    action = "open" if tab == "overview" else "tab"
    return client.post(url, {"action": action, "tab": tab, "enrollment_id": enrollment})


def _offered(html: str) -> tuple[set[str], set[str]]:
    """Tab buttons and phone-picker options offered by one render."""
    nav = html.split('class="patient-workspace-tabs"')[1].split("</nav>", maxsplit=1)[0]
    picker = html.split('id="patient-workspace-section"')[1].split(
        "</select>", maxsplit=1
    )[0]
    buttons = {key for key in SECTIONS if f'value="{key}"' in nav}
    options = {key for key in SECTIONS if f'<option value="{key}"' in picker}
    return buttons, options


def test_sections_deliver_only_the_patients_own_populated_rows(
    rbac_graph: RbacGraph, settings: SettingsWrapper
) -> None:
    world = _populated(rbac_graph, settings)
    # Both comparators exist: each patient has one plan of their own.
    with owner_context(rbac_graph.organization_a):
        assert CarePlan.objects.filter(enrollment_id=world.own).count() == 1
        assert CarePlan.objects.filter(enrollment_id=world.other).count() == 1
    colleague = User.objects.get(pk=world.colleague)
    colleague.set_password(RBAC_RAW_CREDENTIAL)
    colleague.save(update_fields=("password",))
    with signed_in(world.colleague) as client:
        url = _url(rbac_graph)
        _open(client, url, world.other)
        theirs = _open(client, url, world.other, "plans").content.decode()
        # The other patient's plan is visible to its own physician only.
        assert theirs.count(MARKER["plans"]) == 1
    url = _url(rbac_graph)
    with signed_in(rbac_graph.physician) as client:
        opened = _open(client, url, world.own)
        assert opened.status_code == 200
        assert _offered(opened.content.decode()) == (set(SECTIONS), set(SECTIONS))
        for tab in SECTIONS:
            html = _open(client, url, world.own, tab).content.decode()
            # Exactly this patient's row: the other patient has the same kinds.
            assert html.count(MARKER[tab]) == 1, tab
            assert gettext(EMPTY[tab]) not in html
        plans = _open(client, url, world.own, "plans").content.decode()
        # Exactly one plan although the other patient also has one.
        assert plans.count(MARKER["plans"]) == 1
        messages = _open(client, url, world.own, "messages").content.decode()
        assert str(world.conversation) in messages
        assert str(world.other_conversation) not in messages


def test_empty_sections_render_their_empty_state(rbac_graph: RbacGraph) -> None:
    chart = chart_world(rbac_graph)
    _workflow_v2(rbac_graph, rbac_graph.physician)
    url = _url(rbac_graph)
    with signed_in(rbac_graph.physician) as client:
        _open(client, url, chart.enrollment)
        for tab in SECTIONS:
            response = _open(client, url, chart.enrollment, tab)
            assert response.status_code == 200
            assert gettext(EMPTY[tab]) in response.content.decode()


@contextmanager
def _bundle_v1(graph: RbacGraph, user: UUID) -> Iterator[None]:
    """Move the membership back to workflow bundle v1 (no tasks.*), as the owner.

    Trusted setup like _narrowed: the runtime session cannot write
    memberships, so the change runs under SET LOCAL ROLE clinic_owner.
    """
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [str(graph.organization_a)],
        )
        cursor.execute("SET LOCAL ROLE clinic_owner")
        cursor.execute(
            "UPDATE clinic_app.identity_userclinicrole SET workflow_bundle_version = 1 "
            "WHERE organization_id = %s AND clinic_id = %s AND user_id = %s",
            [str(graph.organization_a), str(graph.clinic_a), str(user)],
        )
        assert cursor.rowcount == 1
    yield


def _assert_absent_and_uniform(
    client: Client, url: str, enrollment: UUID, section: str
) -> None:
    after = _open(client, url, enrollment)
    assert after.status_code == 200
    buttons, options = _offered(after.content.decode())
    assert section not in buttons
    assert section not in options
    direct = _open(client, url, enrollment, section)
    forged = _open(client, url, enrollment, "laboratory")
    assert direct.status_code == forged.status_code == 403
    assert direct.content == forged.content


def _keep_observation_access(graph: RbacGraph, enrollment: UUID) -> None:
    """Keep the chart open as an allied professional after physician revocation."""
    role = UserClinicRole.Role.ALLIED_PROFESSIONAL
    with owner_context(graph.organization_a):
        UserClinicRole.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            user_id=graph.physician,
            role=role,
        )
        ProfessionalRegistration.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            user_id=graph.physician,
            role=role,
            council="CRP",
            number="SINTETICO-086",
            jurisdiction="SP",
            specialty="Sintetico",
            status="regular",
            valid_from=timezone.now() - timedelta(days=1),
            valid_to=timezone.now() + timedelta(days=1),
        )
        CareTeamMembership.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            patient_enrollment_id=enrollment,
            user_id=graph.physician,
            role=role,
            valid_from=timezone.now() - timedelta(days=1),
            valid_to=timezone.now() + timedelta(days=1),
        )


@contextmanager
def _revoke_inbox_role(graph: RbacGraph) -> Iterator[None]:
    with owner_context(graph.organization_a), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE clinic_owner")
        assert (
            UserClinicRole.objects.filter(
                clinic_id=graph.clinic_a,
                user_id=graph.physician,
                role=UserClinicRole.Role.PHYSICIAN,
            ).update(revoked_at=timezone.now())
            == 1
        )
    yield


@pytest.mark.parametrize("section", ["results", "plans", "messages"])
def test_a_section_without_its_grant_is_absent_and_denied_like_unknown(
    rbac_graph: RbacGraph, settings: SettingsWrapper, section: str
) -> None:
    world = _populated(rbac_graph, settings)
    # Trusted setup before the runtime-role session: the narrowing owner.
    owner, _enrollment = permission_actor(rbac_graph, "owner")
    url = _url(rbac_graph)
    if section == "messages":
        _keep_observation_access(rbac_graph, world.own)
    with signed_in(rbac_graph.physician) as client:
        before = _open(client, url, world.own)
        assert all(
            section in controls for controls in _offered(before.content.decode())
        )
        populated = _open(client, url, world.own, section)
        assert populated.status_code == 200
        assert populated.content.decode().count(MARKER[section]) == 1
        if section == "messages":
            assert str(world.conversation) in populated.content.decode()
        revoke = {
            "results": _narrowed(rbac_graph, owner, "result.read"),
            "plans": _bundle_v1(rbac_graph, rbac_graph.physician),
            "messages": _revoke_inbox_role(rbac_graph),
        }[section]
        with revoke:
            following = _open(client, url, world.own)
            # The next request no longer offers the section: either the
            # session ended at the grant change, or the section is gone.
            if following.status_code == 200:
                assert all(
                    section not in controls
                    for controls in _offered(following.content.decode())
                )
                _assert_absent_and_uniform(client, url, world.own, section)
            else:
                assert following.status_code == 302
                assert following["Location"].startswith("/auth/login/")
    with signed_in(rbac_graph.physician) as fresh:
        _assert_absent_and_uniform(fresh, url, world.own, section)


def test_messages_follow_inbox_roles_and_charts_follow_clinical_scope(
    rbac_graph: RbacGraph, settings: SettingsWrapper
) -> None:
    _populated(rbac_graph, settings)
    actor, enrolled = permission_actor(rbac_graph, "nurse")
    nurse = User.objects.get(pk=actor)
    nurse.set_password(RBAC_RAW_CREDENTIAL)
    nurse.save(update_fields=("password",))
    url = _url(rbac_graph)
    # A nurse records observations; no inbox purpose and no narrative read.
    with signed_in(actor) as client:
        opened = _open(client, url, enrolled)
        assert opened.status_code == 200
        assert _offered(opened.content.decode()) == (set(), set())
        for tab in SECTIONS:
            direct = _open(client, url, enrolled, tab)
            forged = _open(client, url, enrolled, "laboratory")
            assert direct.status_code == forged.status_code == 403
            assert direct.content == forged.content


def test_another_clinics_selector_is_the_uniform_denial(
    rbac_graph: RbacGraph, settings: SettingsWrapper
) -> None:
    world = _populated(rbac_graph, settings)
    foreign = _url(rbac_graph, rbac_graph.clinic_b)
    with signed_in(rbac_graph.physician) as client:
        replies = [
            _open(client, foreign, selector, tab)
            for selector in (world.own, uuid4())
            for tab in ("overview", *SECTIONS)
        ]
        assert {reply.status_code for reply in replies} == {403}
        assert len({reply.content for reply in replies}) == 1
        # No record identifier reaches a URL: selectors travel in POST bodies.
        assert str(world.own) not in foreign


def test_units_print_as_symbols_while_stored_values_stay_byte_identical(
    rbac_graph: RbacGraph,
) -> None:
    chart = chart_world(rbac_graph)
    url = _url(rbac_graph)
    with signed_in(rbac_graph.physician) as client:
        _open(client, url, chart.enrollment)
        saved = client.post(
            url,
            {
                "action": "vitals",
                "tab": "vitals",
                "enrollment_id": chart.enrollment,
                "vitals-temperature": "37,5",
                "vitals-systolic_bp": "120",
                "vitals-weight": "70,0",
                "vitals-height": "175",
                "vitals-provenance": "observed",
            },
        )
        html = saved.content.decode()
    assert saved.status_code == 200
    assert "37,5 \u00b0C" in html
    assert "120 mmHg" in html
    assert "kg/m\u00b2" in html
    assert " Cel<" not in html
    assert "mm[Hg]" not in html.split('name="observation-unit"')[0]
    with owner_context(rbac_graph.organization_a):
        stored = {
            row.kind: {"unit": row.unit, "value": row.value}
            for row in Observation.objects.filter(patient_id=chart.patient)
        }
    assert stored["temperature"]["unit"] == "Cel"
    assert stored["temperature"]["value"]["value"] == "37.5"
    assert stored["systolic_bp"]["unit"] == "mm[Hg]"
    assert stored["bmi"]["unit"] == "kg/m2"
    destination = os.environ.get("T86_PERSISTED_VALUES")
    if destination:
        Path(destination).write_text(
            json.dumps(
                {
                    kind: {"unit": row["unit"], "value": row["value"]}
                    for kind, row in stored.items()
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
