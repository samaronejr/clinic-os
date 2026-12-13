"""Observe the patient-workspace section readers at their permission root."""

from __future__ import annotations

from typing import TYPE_CHECKING

from apps.ehr.longitudinal_access import PatientScope
from apps.ehr.workspace_presenter import _section_open
from apps.intake.models import PatientClinicEnrollment
from apps.workflows.care.access import enrollment_plans

from identity.nonstaff_differential import DifferentialProbe
from identity.permission_support import owner_context

if TYPE_CHECKING:
    from identity.nonstaff_subjects import NonstaffSubjects
    from rbac_fixtures import RbacGraph

PLANS = "apps.workflows.care.access.enrollment_plans"
SECTION = "apps.ehr.workspace_presenter._section_open"
SYMBOLS = frozenset({PLANS, SECTION})


def workspace_probes(
    data: NonstaffSubjects, graph: RbacGraph
) -> list[DifferentialProbe]:
    """Run both readers as the census actor; clinic_app.has_permission refuses.

    enrollment_plans asks tasks.view before any row; _section_open asks the
    owning app's rule for Plans (tasks.view) and Results (patient-scoped
    result.read) and returns False when refused.
    """
    with owner_context(graph.organization_a):
        patient = PatientClinicEnrollment.objects.get(pk=data.op.enrollment).patient_id
    scope = PatientScope(
        enrollment_id=data.op.enrollment,
        organization_id=graph.organization_a,
        clinic_id=graph.clinic_a,
        patient_id=patient,
        user_id=data.actor.pk,
    )
    return [
        DifferentialProbe(
            PLANS,
            lambda: enrollment_plans(
                clinic_id=graph.clinic_a, enrollment_id=data.op.enrollment, limit=1
            ),
            expected=False,
        ),
        DifferentialProbe(
            SECTION,
            lambda: _section_open(key="plans", scope=scope),
            bool,
            expected=False,
        ),
        DifferentialProbe(
            SECTION,
            lambda: _section_open(key="results", scope=scope),
            bool,
            expected=False,
        ),
    ]
