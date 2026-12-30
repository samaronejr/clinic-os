"""Read the patient workspace through current scoped policies."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.utils import timezone
from django.utils.translation import gettext as _

from apps.comms.inbox_queries import STATES as CONVERSATION_STATES
from apps.comms.inbox_queries import list_conversations, visible_purposes
from apps.ehr.longitudinal_access import patient_scope
from apps.ehr.longitudinal_values import CODES, unit_symbol
from apps.ehr.models import (
    ClinicalDocumentVersion,
    Encounter,
    EncounterAddendum,
    Episode,
    MedicationStatement,
    Observation,
)
from apps.ehr.note_models import CopiedNoteBlock, RestrictedNote
from apps.ehr.pack_models import SpecialtyEntry, SpecialtyPack
from apps.ehr.services import ClinicalAccessDeniedError
from apps.ehr.specialty_forms import specialty_forms
from apps.ehr.timeline import TIMELINE_KINDS, TimelineFilters, timeline
from apps.ehr.workspace_forms import MedicationForm, ObservationForm, VitalsForm
from apps.identity.current_context import CurrentActorError, require_permission
from apps.identity.models import Clinic
from apps.intake.models import PatientClinicEnrollment
from apps.orders.queries import workspace_results
from apps.orders.values import OrdersAccessDeniedError
from apps.workflows.care.access import enrollment_plans
from apps.workflows.care.vocab import (
    ACTION_KIND_LABELS,
    ACTION_STATE_LABELS,
    PLAN_STATE_LABELS,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.forms import Form

    from apps.ehr.longitudinal_access import PatientScope

TABS = (
    ("overview", _("Overview"), "o"),
    ("timeline", _("Timeline"), "t"),
    ("encounters", _("Encounters"), "e"),
    ("medications", _("Medications"), "m"),
    ("results", _("Results"), "r"),
    ("vitals", _("Vitals and observations"), "v"),
    ("documents", _("Documents"), "d"),
    ("plans", _("Plans"), "p"),
    ("forms", _("Forms"), "f"),
    ("messages", _("Messages"), "c"),
    ("specialty", _("Specialty records"), "s"),
)
# These open from "Mais", at the end of the tab row.
MORE_TABS: Final = frozenset({"documents", "plans", "forms", "messages", "specialty"})
# Read as a pair, but only when both halves were measured at the same moment.
BLOOD_PRESSURE: Final = ("systolic_bp", "diastolic_bp")
# Results, plans and conversations are owned by Results, care coordination and
# Messages; the workspace reads them through those features' own scoped queries.
CARE_PLAN_LIMIT = 20


def _results_context(*, scope: PatientScope) -> dict[str, object]:
    """List current filed results; a refused reader gets the restricted notice."""
    try:
        rows = workspace_results(
            clinic_id=scope.clinic_id, enrollment_id=scope.enrollment_id
        )
    except OrdersAccessDeniedError:
        return {"section_restricted": True}
    return {"results": rows}


def _plans_context(*, scope: PatientScope) -> dict[str, object]:
    """Care plans with their actions, labelled from the closed vocabularies."""
    try:
        plans = enrollment_plans(
            clinic_id=scope.clinic_id,
            enrollment_id=scope.enrollment_id,
            limit=CARE_PLAN_LIMIT,
        )
    except CurrentActorError:
        return {"section_restricted": True}
    return {
        "care_plans": [
            {
                "plan": plan,
                "state_label": PLAN_STATE_LABELS[plan.state],
                "actions": [
                    {
                        "action": action,
                        "kind_label": _(ACTION_KIND_LABELS[action.kind]),
                        "state_label": ACTION_STATE_LABELS[action.state],
                    }
                    for action in plan.ordered_actions
                ],
            }
            for plan in plans
        ]
    }


def _messages_context(*, scope: PatientScope) -> dict[str, object]:
    """List the patient's conversations the actor may open, folder by folder."""
    try:
        rows = [
            row
            for state in CONVERSATION_STATES
            for row in list_conversations(
                clinic_id=scope.clinic_id,
                state=state,
                enrollment_id=scope.enrollment_id,
            )
        ]
    except CurrentActorError:
        return {"section_restricted": True}
    return {"conversations": rows}


def _beside_the_trend(
    *, shown: str, latest: dict[str, Observation]
) -> tuple[list[Observation], list[Observation]]:
    """Take the newest value of the kind on show, and the other half of a pressure.

    Two halves lead together only when they carry the same time of measurement.
    Otherwise the newer one leads alone, and the other one follows as older.
    """
    if shown not in latest:
        return [], []
    kinds = BLOOD_PRESSURE if shown in BLOOD_PRESSURE else (shown,)
    found = [latest[key] for key in kinds if key in latest]
    moment = max(item.effective_at for item in found)
    return (
        [item for item in found if item.effective_at == moment],
        [item for item in found if item.effective_at != moment],
    )


def _vitals_context(
    *, scope: PatientScope, zone: ZoneInfo, named: str
) -> dict[str, object]:
    """Build one unit-consistent chart and table from the same authorized values.

    The chart shows the kind the person named, else the first in the vocabulary
    that has a value: blood pressure leads it. Without a number there is no chart.
    """
    observations = list(
        Observation.objects.filter(
            clinic_id=scope.clinic_id, patient_id=scope.patient_id
        ).order_by("-effective_at", "-created_at")[:200]
    )
    latest: dict[str, Observation] = {}
    for item in observations:
        latest.setdefault(item.kind, item)
    kinds = {key: code for key, code in CODES.items() if not code.choices}
    chosen = named if observations and named in kinds else ""
    shown = chosen or next((key for key in kinds if key in latest), "")
    context: dict[str, object] = {
        "observations": observations,
        "trend_kind": shown,
        "trend_chosen": chosen,
    }
    if not shown:
        return context
    code = kinds[shown]
    series = list(reversed([o for o in observations if o.kind == shown][:25]))
    newest, older = _beside_the_trend(shown=shown, latest=latest)
    context.update(
        newest=newest,
        older=older,
        trend_choices=[(key, choice.label) for key, choice in kinds.items()],
        chart_labels=[
            timezone.localtime(o.effective_at, zone).strftime("%d/%m/%Y %H:%M")
            for o in series
        ],
        chart_series=[
            {"name": str(code.label), "values": [o.value["value"] for o in series]}
        ],
        chart_title=f"{code.label} ({unit_symbol(code.unit)})",
        chart_state="default" if series else "empty",
    )
    return context


def _notes_context(*, scope: PatientScope) -> dict[str, object]:
    """List readable source notes and the current author's retained copy receipts."""
    context: dict[str, object] = {}
    versions = list(
        ClinicalDocumentVersion.objects.filter(
            document__encounter__clinic_id=scope.clinic_id,
            document__encounter__patient_id=scope.patient_id,
        )
        .select_related("document__encounter", "template")
        .order_by("-created_at")[:100]
    )
    context["notes"] = [
        {
            "version": v,
            "owned": v.author_id == scope.user_id,
            "restricted": RestrictedNote.objects.filter(
                document_id=v.document_id
            ).exists(),
            "copies": CopiedNoteBlock.objects.filter(target=v),
        }
        for v in versions
    ]
    context["drafts"] = [
        v for v in versions if v.state == "draft" and v.author_id == scope.user_id
    ]
    context["encounters"] = (
        Encounter.objects.filter(
            clinic_id=scope.clinic_id, patient_id=scope.patient_id, state="open"
        )
        .exclude(physician_id=scope.user_id)
        .order_by("-created_at")[:50]
    )
    context["addenda"] = EncounterAddendum.objects.filter(
        clinic_id=scope.clinic_id,
        patient_id=scope.patient_id,
        author_id=scope.user_id,
    ).order_by("-created_at")[:50]
    context["patient_encounters"] = Encounter.objects.filter(
        clinic_id=scope.clinic_id, patient_id=scope.patient_id
    ).order_by("-created_at")[:100]
    return context


def _medications_context(*, scope: PatientScope) -> dict[str, object]:
    """List reported and reconciled medication statements, newest first."""
    return {
        "medications": MedicationStatement.objects.filter(
            clinic_id=scope.clinic_id, patient_id=scope.patient_id
        ).order_by("-effective_at", "-pk")[:100]
    }


def _documents_context(*, scope: PatientScope) -> dict[str, object]:
    """List encounters whose documents the reader may open."""
    return {
        "document_encounters": Encounter.objects.filter(
            clinic_id=scope.clinic_id, patient_id=scope.patient_id
        ).order_by("-created_at")[:100]
    }


def _section_open(*, key: str, scope: PatientScope) -> bool:
    """Ask the owning app's read rule whether this section may be opened.

    Results follow orders (``result.read`` for this patient), plans follow
    care coordination (``tasks.view``) and messages follow the inbox (a
    purpose the actor's roles may read). Every other section is open.
    """
    try:
        if key == "results":
            require_permission(
                "result.read",
                clinic_id=scope.clinic_id,
                patient_enrollment_id=scope.enrollment_id,
            )
        elif key == "plans":
            require_permission("tasks.view", clinic_id=scope.clinic_id)
        elif key == "messages":
            return bool(visible_purposes(scope.clinic_id))
    except CurrentActorError:
        return False
    return True


# Read-only sections: each tab key loads only its own rows.
SECTION_CONTEXTS: Final[dict[str, Callable[..., dict[str, object]]]] = {
    "medications": _medications_context,
    "encounters": _notes_context,
    "results": _results_context,
    "documents": _documents_context,
    "plans": _plans_context,
    "messages": _messages_context,
}


def _editing_permissions(*, scope: PatientScope) -> dict[str, bool]:
    """Describe editable controls without replacing any domain authorization."""
    permissions: dict[str, bool] = {}
    for action in ("write", "observe"):
        try:
            patient_scope(
                clinic_id=scope.clinic_id,
                enrollment_id=scope.enrollment_id,
                action=action,
            )
            permissions[action] = True
        except ClinicalAccessDeniedError:
            permissions[action] = False
    return permissions


def workspace_context(
    *,
    scope: PatientScope,
    tab: str,
    filters: TimelineFilters,
    forms: dict[str, Form],
    trend_kind: str,
) -> dict[str, object]:
    """Materialize bounded authorized rows, with a chart/table from the same values."""
    clinic = Clinic.objects.get(pk=scope.clinic_id)
    zone_name = clinic.timezone
    if zone_name is None:
        raise ClinicalAccessDeniedError
    enrollment = PatientClinicEnrollment.objects.select_related("patient").get(
        pk=scope.enrollment_id, clinic_id=scope.clinic_id
    )
    try:
        require_permission(
            "clinical.read",
            clinic_id=scope.clinic_id,
            patient_enrollment_id=scope.enrollment_id,
        )
        narrative = True
    except CurrentActorError:
        narrative = False
    if tab not in {"overview", "vitals", "timeline"} and not narrative:
        raise ClinicalAccessDeniedError
    # A section the actor may not open is the same denial as an unknown one.
    if not _section_open(key=tab, scope=scope):
        raise ClinicalAccessDeniedError
    permissions = _editing_permissions(scope=scope)
    tabs = [
        {"key": key, "label": label, "shortcut": shortcut}
        for key, label, shortcut in TABS
        if (narrative or key in {"overview", "vitals", "timeline"})
        and _section_open(key=key, scope=scope)
    ]
    more = [item for item in tabs if item["key"] in MORE_TABS]
    context: dict[str, object] = {
        "clinic_id": scope.clinic_id,
        "clinic": clinic,
        "enrollment": enrollment,
        "tab": tab,
        "tabs": tabs,
        "row_tabs": [item for item in tabs if item not in more],
        "more_tabs": more,
        "more_open": next((item["label"] for item in more if item["key"] == tab), ""),
        "can_write": permissions["write"],
        "can_narrative": narrative,
        "can_observe": permissions["observe"],
        "forms": forms,
        "command_id": uuid4(),
        "render_id": uuid4(),
        "filters": filters,
        "timeline_kinds": TIMELINE_KINDS,
    }
    context["page"] = timeline(
        clinic_id=scope.clinic_id, enrollment_id=scope.enrollment_id, filters=filters
    )
    if tab in {"overview", "vitals"}:
        context.update(
            _vitals_context(scope=scope, zone=ZoneInfo(zone_name), named=trend_kind)
        )
    if tab in SECTION_CONTEXTS:
        context.update(SECTION_CONTEXTS[tab](scope=scope))
    if narrative:
        context["episodes"] = Episode.objects.filter(
            clinic_id=scope.clinic_id, patient_id=scope.patient_id
        ).order_by("-opened_at")[:100]
    if tab == "specialty":
        forms.update(
            {
                name: forms.get(name) or form
                for name, form in specialty_forms(scope=scope).items()
            }
        )
        context["specialty_packs"] = SpecialtyPack.objects.filter(
            clinic_id=scope.clinic_id, uninstalled_at__isnull=True
        ).order_by("position", "key")
        context["specialty_entries"] = SpecialtyEntry.objects.filter(
            clinic_id=scope.clinic_id, encounter__patient_id=scope.patient_id
        ).order_by("-created_at")[:100]
    return context


def empty_forms() -> dict[str, Form]:
    """Give each native form its own field namespace."""
    return {
        "vitals": VitalsForm(prefix="vitals"),
        "observation": ObservationForm(prefix="observation"),
        "medication": MedicationForm(prefix="medication"),
    }
