"""The active patient context behind the shell's patient banner.

One patient per clinic may be in context. The context lives in the
server-side session (never a URL, title, cookie value or browser storage) and
is re-authorized on each authorized render in the same clinic: a revoked grant
hides the banner and drops that clinic's context then. Other clinics never use
that pin, and refusals never mutate it. Pages displaying one patient's record
(``PATIENT_BOUND_VIEWS``) must bind that patient in the same request; otherwise it is
suppressed rather than risk naming a different patient above the record.

Switching patients goes through registered context-switch guards (the hook
todo 27 attaches draft binding to and todo 40 attaches capture binding to).
A guard that reports bound work blocks the switch until the user explicitly
discards; the server never retargets bound work to the new patient.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

from django.http import Http404
from django.utils.text import Truncator
from django.utils.translation import gettext, ngettext

from apps.core.navigation import PATIENT_ACTIONS, Destination, allows
from apps.ehr.history import history_encounter, read_history
from apps.ehr.models import Encounter
from apps.ehr.services import ClinicalAccessDeniedError
from apps.identity.current_context import CurrentActorError, require_permission
from apps.identity.models import UserClinicRole
from apps.intake.alias_access import patient_alias_set
from apps.intake.demographics import demographics_profile
from apps.intake.models import PatientClinicEnrollment
from apps.intake.services import PatientAccessDeniedError
from apps.scheduling.agenda_presenter import clinic_local_today

if TYPE_CHECKING:
    from django.http import HttpRequest

logger = logging.getLogger(__name__)

SESSION_PREFIX: Final = "workspace.patient."
BOUND_ATTRIBUTE: Final = "_clinic_workspace_bound_patient"
AUDIT_ATTRIBUTE: Final = "_clinic_workspace_patient_audit"
DEMOGRAPHICS_READ: Final = "demographics.read"
CHART_VIEW: Final = "ehr:patient-workspace"
# Every staff view that renders one patient's record. A view listed here
# shows the banner only for the patient it bound in the same request.
PATIENT_BOUND_VIEWS: Final = frozenset(
    {
        "ai:chart-assistant",
        "ai:decision-support",
        "ehr:encounter",
        "ehr:patient-workspace",
        "ehr:history",
        "ehr:attachments",
        "intake:patient-contacts",
        "intake:patient-access",
        "intake:patient-demographics",
        "intake:patient-timeline",
        "intake:questionnaire-staff",
        "prescription:draft",
        "prescription:draft-encounter",
        "prescription:review",
        "prescription:signing",
        "teleconsult:staff",
    }
)


@dataclass(frozen=True, slots=True)
class ContextSwitch:
    """A requested change of the clinic's patient in context."""

    clinic_id: UUID
    from_enrollment_id: UUID | None
    to_enrollment_id: UUID | None


@dataclass(frozen=True, slots=True)
class SwitchConsequence:
    """Work bound to the current patient that a switch would abandon."""

    key: str
    message: str


class ContextSwitchGuard(Protocol):
    """Server-side hook consulted before the patient in context changes."""

    def check(self, switch: ContextSwitch) -> SwitchConsequence | None:
        """Return the consequence of switching, or ``None`` when nothing is bound."""

    def discard(self, switch: ContextSwitch) -> None:
        """Release the bound work after the user chose to discard it."""


_GUARDS: dict[str, ContextSwitchGuard] = {}


def register_context_switch_guard(key: str, guard: ContextSwitchGuard) -> None:
    """Attach one guard (draft binding, capture binding) by a stable key."""
    if key in _GUARDS:
        msg = f"context-switch guard already registered: {key}"
        raise ValueError(msg)
    _GUARDS[key] = guard


def unregister_context_switch_guard(key: str) -> None:
    """Detach a guard (tests and app teardown only)."""
    _GUARDS.pop(key, None)


def switch_consequences(switch: ContextSwitch) -> tuple[SwitchConsequence, ...]:
    """Ask every guard what the switch would abandon, in registration order."""
    found = (guard.check(switch) for guard in tuple(_GUARDS.values()))
    return tuple(consequence for consequence in found if consequence is not None)


def discard_bound_work(switch: ContextSwitch) -> None:
    """Let every guard release its bound work before the context changes."""
    pending = [
        guard for guard in tuple(_GUARDS.values()) if guard.check(switch) is not None
    ]
    for guard in pending:
        guard.discard(switch)


def _session_key(clinic_id: UUID) -> str:
    return f"{SESSION_PREFIX}{clinic_id}"


def _parse(raw: object) -> UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def current_patient(request: HttpRequest, clinic_id: UUID) -> UUID | None:
    """Return the enrollment in the clinic's session context, if any."""
    enrollment_id = _parse(request.session.get(_session_key(clinic_id)))
    if enrollment_id is not None and not patient_context_allowed(
        clinic_id=clinic_id, enrollment_id=enrollment_id
    ):
        return None
    return enrollment_id


def set_patient_context(
    request: HttpRequest, *, clinic_id: UUID, enrollment_id: UUID
) -> None:
    """Store one authorized enrollment as the clinic's patient in context."""
    if not patient_context_allowed(clinic_id=clinic_id, enrollment_id=enrollment_id):
        raise Http404
    request.session[_session_key(clinic_id)] = str(enrollment_id)


def clear_patient_context(request: HttpRequest, *, clinic_id: UUID) -> None:
    """Drop the clinic's patient context (close, revocation or stale record)."""
    request.session.pop(_session_key(clinic_id), None)
    if _bound(request, clinic_id) is not None:
        delattr(request, BOUND_ATTRIBUTE)


def bind_patient_context(
    request: HttpRequest,
    *,
    clinic_id: UUID,
    enrollment_id: UUID,
    encounter_id: UUID | None = None,
    record_view: bool = True,
) -> None:
    """Record the patient a record page is rendering, after its own authorization.

    Called by patient-bound views once their service has authorized the read;
    the banner then names exactly this patient on this response. Persistence
    waits until the tenant middleware has the completed, non-refused response:
    authorizing the encounter does not authorize every subsequent action.
    ``record_view`` decides whether the banner's own profile read writes the
    viewed audit event; a view re-rendering a rejected write passes ``False``.
    """
    if not patient_context_allowed(clinic_id=clinic_id, enrollment_id=enrollment_id):
        return
    setattr(request, BOUND_ATTRIBUTE, (clinic_id, enrollment_id, encounter_id))
    setattr(request, AUDIT_ATTRIBUTE, record_view)


def persist_bound_patient_context(request: HttpRequest) -> None:
    """Persist the validated binding after the whole response is authorized."""
    bound = getattr(request, BOUND_ATTRIBUTE, None)
    if bound is not None:
        clinic_id, enrollment_id, _encounter_id = bound
        request.session[_session_key(clinic_id)] = str(enrollment_id)


def patient_context_allowed(
    *, clinic_id: UUID, enrollment_id: UUID | None = None
) -> bool:
    """Read-only authority check; cleanup belongs to an authorized render."""
    try:
        require_permission(DEMOGRAPHICS_READ, clinic_id=clinic_id)
    except CurrentActorError:
        return False
    return (
        enrollment_id is None
        or PatientClinicEnrollment.objects.filter(
            pk=enrollment_id, clinic_id=clinic_id
        ).exists()
    )


def bind_encounter_context(request: HttpRequest, encounter: Encounter) -> None:
    """Pin the patient of an already authorized encounter on a clinical page."""
    enrollment_id = enrollment_for_patient(
        clinic_id=encounter.clinic_id, patient_id=encounter.patient_id
    )
    if enrollment_id is None:
        raise Http404
    bind_patient_context(
        request,
        clinic_id=encounter.clinic_id,
        enrollment_id=enrollment_id,
        encounter_id=encounter.pk,
    )


def enrollment_for_patient(*, clinic_id: UUID, patient_id: UUID) -> UUID | None:
    """Return the clinic enrollment of an organization patient, if any."""
    return (
        PatientClinicEnrollment.objects.filter(
            clinic_id=clinic_id, patient_id=patient_id
        )
        .values_list("pk", flat=True)
        .first()
    )


@dataclass(frozen=True, slots=True)
class MaskedIdentifier:
    """A document identifier shown masked (todo 17 supplies CPF/CNS)."""

    kind: str
    masked: str


# The letters that one line of the bar holds: on a phone, and where the bar is wide.
PHONE_LETTERS: Final = 42
WIDE_LETTERS: Final = 70


@dataclass(frozen=True, slots=True)
class AllergyLine:
    """The active allergies, in the physician's words, as the bar's line shows them.

    ``everything`` is the whole list, for a line that shows less than all of it.
    """

    label: str
    phone: str
    wide: str
    everything: tuple[str, ...] = ()


def _names_on_line(names: tuple[str, ...], letters: int) -> str:
    """Name as many as the line holds and count the others; never name none."""
    rest = ""
    for count in range(len(names), 0, -1):
        others = len(names) - count
        rest = " " + gettext("and %(count)s more") % {"count": others} if others else ""
        line = "; ".join(names[:count]) + rest
        if len(line) <= letters:
            return line
    return Truncator(names[0]).chars(letters - len(rest), truncate="…") + rest


def allergy_line(names: tuple[str, ...]) -> AllergyLine | None:
    """Lay the active allergies out for the bar; ``None`` when there is none."""
    if not names:
        return None
    label = gettext("Allergy") if len(names) == 1 else gettext("Allergies")
    room = len(label) + 2
    phone = _names_on_line(names, PHONE_LETTERS - room)
    wide = _names_on_line(names, WIDE_LETTERS - room)
    complete = phone == wide == "; ".join(names)
    return AllergyLine(label, phone, wide, () if complete else names)


@dataclass(frozen=True, slots=True)
class PatientBanner:
    """Minimum-necessary identity of the patient in context."""

    enrollment_id: UUID
    name: str
    social_name: str
    age_label: str
    identifiers: tuple[MaskedIdentifier, ...]
    allergy_state: str
    allergy_label: str
    allergies: AllergyLine | None
    active_encounter: bool
    delegate: bool
    restricted: bool
    actions: tuple[Destination, ...]
    bound: bool
    unified_at: datetime | None = None


def age_label(birth_date: date | None, today: date) -> str:
    """Return the completed years at the clinic-local date, in words."""
    if birth_date is None:
        return gettext("Age not informed")
    years = today.year - birth_date.year
    if (today.month, today.day) < (birth_date.month, birth_date.day):
        years -= 1
    years = max(years, 0)
    return ngettext("%(age)s year", "%(age)s years", years) % {"age": years}


def _allergy_flag(
    clinic_id: UUID, encounter_id: UUID | None
) -> tuple[str, str, AllergyLine | None]:
    """Read the allergy assessment through the audited clinical history service.

    Only a banner with a visit that lets the actor read the history carries the
    flag; everyone else gets no allergy statement at all, so an unreadable
    history is never presented as an absence.
    """
    if encounter_id is None:
        return "", "", None
    try:
        history = read_history(
            clinic_id=clinic_id, encounter_id=encounter_id, kind="allergy"
        )
    except ClinicalAccessDeniedError:
        return "", "", None
    if history.state == "documented":
        active = tuple(
            " ".join(entry.description.split())
            for entry in history.entries
            if entry.status == "active"
        )
        label = ngettext(
            "%(count)s active allergy", "%(count)s active allergies", len(active)
        ) % {"count": len(active)}
        return "documented", label, allergy_line(active)
    if history.state == "none_documented":
        return "none_documented", gettext("No allergy documented"), None
    return "not_assessed", gettext("Allergies not assessed"), None


def _bound(request: HttpRequest, clinic_id: UUID) -> tuple[UUID, UUID | None] | None:
    bound = getattr(request, BOUND_ATTRIBUTE, None)
    if not isinstance(bound, tuple) or bound[0] != clinic_id:
        return None
    return bound[1], bound[2]


def resolve_patient_banner(  # noqa: PLR0913 - the banner needs the whole shell scope
    request: HttpRequest,
    *,
    clinic_id: UUID,
    timezone: str,
    roles: frozenset[str],
    granted: frozenset[str],
    view_name: str,
) -> PatientBanner | None:
    """Return the banner for this response, or ``None`` when no context applies."""
    if not patient_context_allowed(clinic_id=clinic_id):
        clear_patient_context(request, clinic_id=clinic_id)
        return None
    bound = _bound(request, clinic_id)
    encounter_id: UUID | None = None
    if bound is not None and view_name != "scheduling:appointment-create":
        enrollment_id, encounter_id = bound
    elif view_name in PATIENT_BOUND_VIEWS or view_name in {
        "intake:patient-list",
        # It names its own patient under the title, where a phone has no room
        # for the bar as well; the next page shows the bar.
        "scheduling:appointment-create",
        "scheduling:appointment-reschedule",
        "scheduling:appointment-cancel",
    }:
        # Keep the pin for the next page, not above a different person's
        # results where it also pushes the second birthday behind mobile nav.
        return None
    else:
        remembered = current_patient(request, clinic_id)
        if remembered is None:
            clear_patient_context(request, clinic_id=clinic_id)
            return None
        if DEMOGRAPHICS_READ not in granted:
            clear_patient_context(request, clinic_id=clinic_id)
            return None
        enrollment_id = remembered
    try:
        profile = demographics_profile(
            clinic_id=clinic_id,
            enrollment_id=enrollment_id,
            record_view=bool(getattr(request, AUDIT_ATTRIBUTE, True)),
        )
    except PatientAccessDeniedError:
        clear_patient_context(request, clinic_id=clinic_id)
        return None
    today = date.fromisoformat(clinic_local_today(timezone))
    aliases = patient_alias_set(clinic_id=clinic_id, patient_id=profile.patient_id)
    history_through = encounter_id
    if view_name == CHART_VIEW and UserClinicRole.Role.PHYSICIAN in roles:
        # The chart is no visit, so it reads through one that the actor may open.
        history_through = history_encounter(
            clinic_id=clinic_id, patient_ids=aliases.patient_ids
        )
    allergy_state, allergy_text, allergies = _allergy_flag(clinic_id, history_through)
    active_encounter = (
        Encounter.objects.filter(
            pk=encounter_id, clinic_id=clinic_id, state=Encounter.State.OPEN
        ).exists()
        if encounter_id is not None
        else Encounter.objects.filter(
            clinic_id=clinic_id,
            patient_id=profile.patient_id,
            state=Encounter.State.OPEN,
        ).exists()
    )
    return PatientBanner(
        enrollment_id=profile.enrollment_id,
        name=(
            profile.values.get("legal_name") or profile.display_name
            if profile.values.get("social_name")
            else profile.display_name
        ),
        social_name=profile.values.get("social_name", ""),
        age_label=age_label(profile.birth_date, today),
        identifiers=tuple(
            MaskedIdentifier(kind=identifier.kind, masked=identifier.masked_value)
            for identifier in profile.identifiers
        ),
        allergy_state=allergy_state,
        allergy_label=allergy_text,
        allergies=allergies,
        active_encounter=active_encounter,
        delegate=False,
        restricted=False,
        actions=tuple(
            action
            for action in PATIENT_ACTIONS
            if view_name not in {"comms:inbox", "workspace-command"}
            and allows(action, roles=roles, granted=granted)
        ),
        bound=bound is not None,
        unified_at=aliases.unified_at,
    )
