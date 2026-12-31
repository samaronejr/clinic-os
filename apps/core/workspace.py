"""Current clinic context, navigation and patient banner for the shared shell.

The destinations come from the ``apps.core.navigation`` registry, filtered by
the actor's permission bundle and each route's own guard; every module route
keeps its own server-side gate. A clinic enters the shell only when the actor's
effective grants open at least one delivered place there, for every role and
whatever page is being rendered; its landing is such a place. Clinic visibility
is bounded by row-level security on the active tenant, so a clinic from another
organization can never be resolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from uuid import UUID

from django.contrib.auth import SESSION_KEY
from django.urls import reverse
from django.utils.translation import gettext as _

from apps.core.navigation import (
    DESTINATIONS,
    PATIENT_ACTIONS,
    NavLink,
    PaletteGroup,
    allows,
    build_navigation,
    destination_url,
    granted_permissions,
)
from apps.core.patient_context import (
    DEMOGRAPHICS_READ,
    PatientBanner,
    resolve_patient_banner,
)
from apps.identity.models import User, UserClinicRole

if TYPE_CHECKING:
    from django.http import HttpRequest

ACTIVE_CLINIC_SESSION_KEY: Final = "active_clinic_id"
PENDING_CLINIC_ATTRIBUTE: Final = "_clinic_workspace_pending_clinic"
DENIED_ATTRIBUTE: Final = "_clinic_workspace_denied"
AUTH_FLOW_VIEWS: Final = frozenset(
    {
        "identity:login",
        "identity:logout",
        "identity:enroll",
        "identity:verify",
        "identity:step-up",
        "identity:passkey-register-begin",
        "identity:passkey-register-finish",
        "identity:passkey-assert-begin",
        "identity:passkey-assert-finish",
    }
)
# Every registered place, sections first, in registry order.
_PLACES: Final = {
    place.key: place
    for destination in DESTINATIONS
    for place in (destination, *destination.entries)
}


@dataclass(frozen=True, slots=True)
class WorkspaceClinic:
    """One clinic whose delivered places the current user may open."""

    id: UUID
    name: str
    timezone: str
    roles: frozenset[str]
    landing_url: str


def _landing(
    clinic_id: UUID, *, roles: frozenset[str], granted: frozenset[str]
) -> str | None:
    """Return the first delivered place the roles and grants open, else ``None``.

    The person's own day comes first, where "Hoje" in the menu leads too:
    Recepção for reception and nurses, My day for physicians. Then the Agenda and
    the working queues: tasks, results for readers who do not book, Finance for
    bundles without booking or organization configuration (task 56), then
    scheduling settings; failing those, the first open place of the registry.
    Every candidate passes the same check as the navigation link to it, so a
    narrowed grant never lands on a route that refuses.
    """
    preferred = [
        _PLACES["today"],
        _PLACES["clinician-today"],
        _PLACES["agenda"],
        _PLACES["tasks"],
    ]
    if "appointment.book" not in granted:
        preferred.append(_PLACES["results"])
    if granted.isdisjoint({"appointment.book", "configuration.organization"}):
        preferred.append(_PLACES["finance"])
    preferred.append(_PLACES["scheduling-settings"])
    place = next(
        (
            place
            for place in (*preferred, *_PLACES.values())
            if allows(place, roles=roles, granted=granted)
        ),
        None,
    )
    return None if place is None else destination_url(place, clinic_id)


@dataclass(frozen=True, slots=True)
class Workspace:
    """Everything the shell needs to orient an authenticated user."""

    username: str
    clinic: WorkspaceClinic | None
    other_clinics: tuple[WorkspaceClinic, ...]
    links: tuple[NavLink, ...]
    section: tuple[NavLink, ...] = ()
    section_label: str = ""
    section_current: str = ""
    palette_groups: tuple[PaletteGroup, ...] = ()
    patient: PatientBanner | None = None
    resume_path: str = ""
    patient_search_notice: str = ""
    can_publish_coverage: bool = False
    can_book_patient: bool = False

    @property
    def home_url(self) -> str:
        """Return the brand link target: the clinic landing or the workspace home."""
        if self.clinic is None:
            return reverse("workspace-home")
        return self.clinic.landing_url


def is_auth_flow(request: HttpRequest) -> bool:
    """Report whether the request renders one of the focused authentication screens."""
    match = request.resolver_match
    return match is not None and match.view_name in AUTH_FLOW_VIEWS


def has_session_identity(request: HttpRequest) -> bool:
    """Report whether the session carries both halves of a tenant identity."""
    session = request.session
    return isinstance(session.get(SESSION_KEY), str) and isinstance(
        session.get("active_org_id"), str
    )


def _parse_uuid(raw_value: object) -> UUID | None:
    if isinstance(raw_value, UUID):
        return raw_value
    if not isinstance(raw_value, str):
        return None
    try:
        return UUID(raw_value)
    except ValueError:
        return None


def _visible_clinics(user_id: UUID) -> tuple[WorkspaceClinic, ...]:
    """Return the clinics with a landing, each resolved from its live grants.

    The same set answers a fresh session, a remembered clinic and a direct
    module URL, so no role waits for a page that widens its shell.
    """
    grouped: dict[UUID, tuple[str, str, set[str]]] = {}
    assignments = (
        UserClinicRole.objects.filter(user_id=user_id)
        .select_related("clinic")
        .order_by("clinic__name", "clinic_id")
    )
    for assignment in assignments:
        clinic = assignment.clinic
        # The database rejects blank zones; str() only narrows the field type.
        zone = str(clinic.timezone)
        entry = grouped.setdefault(clinic.pk, (clinic.name, zone, set()))
        entry[2].add(assignment.role)
    clinics: list[WorkspaceClinic] = []
    for clinic_id, (name, zone, assigned) in grouped.items():
        roles = frozenset(assigned)
        landing = _landing(
            clinic_id, roles=roles, granted=granted_permissions(clinic_id)
        )
        if landing is not None:
            clinics.append(
                WorkspaceClinic(
                    id=clinic_id,
                    name=name,
                    timezone=zone,
                    roles=roles,
                    landing_url=landing,
                )
            )
    return tuple(clinics)


def _select_clinic(
    request: HttpRequest,
    clinics: tuple[WorkspaceClinic, ...],
) -> WorkspaceClinic | None:
    by_id = {clinic.id: clinic for clinic in clinics}
    remembered = _parse_uuid(request.session.get(ACTIVE_CLINIC_SESSION_KEY))
    # Refusals display the remembered/default clinic without persisting it.
    # The requested clinic must not influence this read-only fallback.
    if getattr(request, DENIED_ATTRIBUTE, False):
        selected = by_id.get(remembered) if remembered is not None else None
        return selected or (clinics[0] if clinics else None)
    match = request.resolver_match
    requested = _parse_uuid(match.kwargs.get("clinic_id")) if match else None
    selected = by_id.get(requested) if requested else None
    if selected is None and remembered is not None:
        selected = by_id.get(remembered)
    if selected is None and clinics:
        selected = clinics[0]
    setattr(request, PENDING_CLINIC_ATTRIBUTE, str(selected.id) if selected else None)
    return selected


def finish_clinic_selection(request: HttpRequest, *, accepted: bool) -> None:
    """Consume pending selection only after the complete request has been accepted.

    Both explicit route selection and the default used by session-scoped views
    remain request-local until then. Refusals and exceptions discard the intent.
    """
    if not hasattr(request, PENDING_CLINIC_ATTRIBUTE):
        return
    selected = getattr(request, PENDING_CLINIC_ATTRIBUTE)
    delattr(request, PENDING_CLINIC_ATTRIBUTE)
    if not accepted or selected == request.session.get(ACTIVE_CLINIC_SESSION_KEY):
        return
    if selected is None:
        request.session.pop(ACTIVE_CLINIC_SESSION_KEY, None)
    else:
        request.session[ACTIVE_CLINIC_SESSION_KEY] = selected


def _targets_clinic(request: HttpRequest, clinic: WorkspaceClinic) -> bool:
    """Report whether the request names no clinic or the shell's own clinic.

    A request for another clinic (refused, so the shell fell back to the
    remembered clinic) shows neither that clinic nor the pinned patient.
    """
    match = request.resolver_match
    requested = match.kwargs.get("clinic_id") if match else None
    return requested is None or _parse_uuid(requested) == clinic.id


def _resume_path(request: HttpRequest, clinic: WorkspaceClinic) -> str:
    """Return the page to come back to after a palette switch.

    Refused requests always resume at the workspace home, including denials
    in the actor's own clinic. Otherwise only a path inside the clinic in
    context is echoed back.
    """
    if getattr(request, DENIED_ATTRIBUTE, False) or not _targets_clinic(
        request, clinic
    ):
        return reverse("workspace-home")
    return request.path


def resolve_workspace(request: HttpRequest) -> Workspace | None:
    """Resolve the shell context for an authenticated request, or ``None``.

    A request refused before URL resolution (the tenant boundary's 403) has no
    trusted identity to read, so the shell stays brand-only for it.
    """
    if request.resolver_match is None:
        return None
    user = request.user
    if not user.is_authenticated or not isinstance(user, User):
        return None
    clinics = _visible_clinics(user.pk)
    clinic = _select_clinic(request, clinics)
    others = tuple(entry for entry in clinics if entry is not clinic)
    if clinic is None:
        return Workspace(user.get_username(), None, others, ())
    view_name = request.resolver_match.view_name
    # A timed grant can change since clinic discovery, even in one request.
    granted = granted_permissions(clinic.id)
    navigation = build_navigation(
        clinic_id=clinic.id,
        timezone=clinic.timezone,
        roles=clinic.roles,
        granted=granted,
        view_name=view_name,
    )
    notice = ""
    if not allows(_PLACES["patients"], roles=clinic.roles, granted=granted):
        notice = (
            _("Your role cannot search for patients. Open Patients to see your visits.")
            if allows(_PLACES["my-patients"], roles=clinic.roles, granted=granted)
            else _("Your role cannot search for patients. Ask reception for help.")
        )
    return Workspace(
        username=user.get_username(),
        patient_search_notice=notice,
        can_book_patient=DEMOGRAPHICS_READ in granted
        and any(
            action.key == "book" and allows(action, roles=clinic.roles, granted=granted)
            for action in PATIENT_ACTIONS
        ),
        can_publish_coverage=allows(
            _PLACES["urgent-coverage"], roles=clinic.roles, granted=granted
        ),
        clinic=clinic,
        other_clinics=others,
        links=navigation.links,
        section=navigation.section,
        section_label=navigation.section_label,
        section_current=navigation.section_current,
        palette_groups=navigation.palette,
        resume_path=_resume_path(request, clinic),
        patient=(
            resolve_patient_banner(
                request,
                clinic_id=clinic.id,
                timezone=clinic.timezone,
                roles=clinic.roles,
                granted=granted,
                view_name=view_name,
            )
            if not getattr(request, DENIED_ATTRIBUTE, False)
            and _targets_clinic(request, clinic)
            else None
        ),
    )


def current_clinic(request: HttpRequest) -> WorkspaceClinic | None:
    """Return the shell's clinic for a request whose path names no clinic.

    The palette endpoints use the clinic the shell last showed (the session's
    remembered clinic when the actor still holds a role there), resolved by
    the same membership query as the shell itself.
    """
    user = request.user
    if (
        request.resolver_match is None
        or not user.is_authenticated
        or not isinstance(user, User)
    ):
        return None
    return _select_clinic(request, _visible_clinics(user.pk))


def clinic_of_actor(user_id: UUID, clinic_id: UUID) -> WorkspaceClinic | None:
    """Return one clinic the actor's grants open a place in, else ``None``.

    Unknown, foreign-organization, unassigned and fully narrowed clinics are
    indistinguishable.
    """
    return next(
        (clinic for clinic in _visible_clinics(user_id) if clinic.id == clinic_id),
        None,
    )
