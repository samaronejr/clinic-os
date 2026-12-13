"""Measure each authorized tab reader through its last template lookup."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.comms.inbox_models import Conversation
from apps.comms.inbox_queries import STATE_LABELS, list_conversations
from apps.ehr.finalization import close_encounter
from apps.ehr.longitudinal_access import patient_scope
from apps.ehr.workspace_presenter import SECTION_CONTEXTS
from apps.orders.services import (
    acknowledge_result,
    ingest_result,
    place_order,
    release_result,
)
from apps.workflows.care.services import create_care_plan_from_version
from apps.workflows.care.vocab import ACTION_STATE_LABELS, PLAN_STATE_LABELS
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.translation import gettext

from ehr.longitudinal_support import chart_world, finalized, second_draft
from ehr.test_autosave import as_actor
from ehr.test_workspace_sections_authz import _narrowed, _workflow_v2
from identity.permission_support import owner_context, permission_actor
from orders.support import ordered, submission
from workflows.test_careplans import instruction, return_in

if TYPE_CHECKING:
    from uuid import UUID

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def _render(graph: RbacGraph, enrollment: UUID, tab: str) -> tuple[str, int]:
    with as_actor(graph, graph.physician):
        scope = patient_scope(
            clinic_id=graph.clinic_a, enrollment_id=enrollment, action="read"
        )
        with CaptureQueriesContext(connection) as queries:
            context = SECTION_CONTEXTS[tab](scope=scope)
            html = render_to_string(
                f"ehr/workspace/{tab}.html",
                {**context, "clinic_id": graph.clinic_a, "csrf_token": "synthetic"},
            )
    return html, len(queries)


def test_plan_actions_are_ordered_without_per_plan_reads(rbac_graph: RbacGraph) -> None:
    graph = rbac_graph
    chart = chart_world(graph)
    _workflow_v2(graph, graph.physician)
    dates: list[str] = []
    counts = []
    for weeks in (3, 6, 9):
        draft = (
            chart.version if not dates else second_draft(graph, chart, graph.physician)
        )
        version = finalized(graph, draft)
        later = return_in(weeks)
        with as_actor(graph, graph.physician):
            plan = create_care_plan_from_version(
                clinic_id=graph.clinic_a,
                version_id=version.pk,
                actions=(later, instruction()),
                idempotency_key=uuid4(),
            )
            # Keep the scheduled encounter open for clinical.read; only one
            # additional unscheduled encounter may be open at a time.
            if draft != chart.version:
                close_encounter(
                    clinic_id=graph.clinic_a, encounter_id=plan.encounter_id
                )
        dates.insert(0, timezone.localtime(later.window_start).strftime("%d/%m/%Y"))
        html, count = _render(graph, chart.enrollment, "plans")
        counts.append(count)
        plans = html.split("data-workspace-plan")[1:]
        for table, date in zip(plans, dates, strict=True):
            assert str(PLAN_STATE_LABELS["active"]) in table
            assert table.count(f"<td>{ACTION_STATE_LABELS['open']}</td>") == 2
            assert table.index(gettext("Patient instruction")) < table.index(
                gettext("Return window")
            )
            assert date in table
    # Actor, permission, plans and one ordered action prefetch.
    assert counts == [5, 5, 5]


def test_results_show_newest_first_without_action_queries(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    world = ordered(graph)
    states = (
        "Released to patient",
        "Acknowledged; not released to patient",
        "Not yet acknowledged or released",
    )
    counts = []
    for index in range(3):
        with as_actor(graph, graph.physician):
            if index:
                order = place_order(
                    clinic_id=graph.clinic_a,
                    enrollment_id=world.enrollment,
                    exam_codes=("cbc",),
                    command_id=uuid4(),
                )
                world = replace(world, order=order)
            receipt = ingest_result(
                clinic_id=graph.clinic_a,
                submission=replace(submission(world), critical=index == 2),
            )
            if index < 2:
                acknowledge_result(
                    clinic_id=graph.clinic_a,
                    version_id=receipt.version_id,
                    disposition="no_action",
                )
            if index == 0:
                release_result(
                    clinic_id=graph.clinic_a,
                    version_id=receipt.version_id,
                    audience="patient",
                )
        html, count = _render(graph, world.enrollment, "results")
        counts.append(count)
        rows = html.split("data-workspace-result")[1:]
        for row, state in zip(reversed(rows), states[: index + 1], strict=True):
            assert gettext(state) in row
        assert (gettext("Critical") in rows[0]) == (index == 2)
    assert counts == [4, 4, 4]


def test_care_threads_keep_folder_order_and_recheck_clinical_read(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    chart = chart_world(graph)
    folders = ("open", "pending", "closed")
    threads: dict[str, list[UUID]] = {state: [] for state in folders}
    counts = []
    for states in (("open",), ("closed", "pending"), folders):
        with owner_context(graph.organization_a):
            for state in states:
                thread = Conversation.objects.create(
                    organization_id=graph.organization_a,
                    clinic_id=graph.clinic_a,
                    channel="portal",
                    purpose="care",
                    state=state,
                    enrollment_id=chart.enrollment,
                    contact_fingerprint=uuid4().hex + uuid4().hex,
                    contact_address="synthetic",
                    last_activity_at=timezone.now(),
                )
                threads[state].insert(0, thread.pk)
        html, count = _render(graph, chart.enrollment, "messages")
        counts.append(count)
        rows = html.split("<tbody>")[1].split("<tr>")[1:]
        expected = [(s, pk) for s in folders for pk in threads[s]]
        for row, (state, pk) in zip(rows, expected, strict=True):
            assert f'value="{pk}"' in row
            assert f"<td>{STATE_LABELS[state]}</td>" in row
    assert counts == [12, 12, 12]

    owner, _ = permission_actor(graph, "owner")
    with (
        _narrowed(graph, owner, "clinical.read"),
        as_actor(graph, graph.physician),
    ):
        for state in folders:
            assert not list_conversations(
                clinic_id=graph.clinic_a, state=state, enrollment_id=chart.enrollment
            )
