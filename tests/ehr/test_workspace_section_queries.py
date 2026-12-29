"""Check clinical.read narrowing on care threads across folder states."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.comms.inbox_models import Conversation
from apps.comms.inbox_queries import list_conversations
from django.utils import timezone

from ehr.longitudinal_support import chart_world
from ehr.test_autosave import as_actor
from ehr.test_workspace_sections_authz import _narrowed
from identity.permission_support import owner_context, permission_actor

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def test_care_threads_recheck_clinical_read_across_folders(
    rbac_graph: RbacGraph,
) -> None:
    graph = rbac_graph
    chart = chart_world(graph)
    folders = ("open", "pending", "closed")
    with owner_context(graph.organization_a):
        for state in folders:
            Conversation.objects.create(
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
    owner, _ = permission_actor(graph, "owner")
    with (
        _narrowed(graph, owner, "clinical.read"),
        as_actor(graph, graph.physician),
    ):
        for state in folders:
            assert not list_conversations(
                clinic_id=graph.clinic_a, state=state, enrollment_id=chart.enrollment
            )
