"""Assigned-physician encounter workspace with honest explicit-save feedback."""

from __future__ import annotations

import contextlib
import logging
from functools import partial
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from apps.core.patient_context import bind_patient_context, enrollment_for_patient
from apps.ehr.autosave import release_draft, section_diff
from apps.ehr.episodes import (
    EncounterEpisodes,
    close_episode,
    encounter_episodes,
    link_encounter,
    open_episode_for_encounter,
)
from apps.ehr.finalization import (
    amend_document,
    discard_draft,
    finalize_version,
)
from apps.ehr.forms import SECTION_LABELS, AmendmentForm, DraftForm
from apps.ehr.models import (
    ClinicalDocumentVersion,
    Encounter,
    EncounterIntakeReference,
    SpecialtyTemplate,
)
from apps.ehr.pack_models import SpecialtyPack
from apps.ehr.services import (
    ClinicalAccessDeniedError,
    ClinicalConflictError,
    assignee_scope,
    author_scope,
    create_draft,
    decided,
    open_encounter,
    open_unscheduled_encounter,
    pinned_read,
    record_clinical_note,
    resume_encounter,
    view_version,
)
from apps.ehr.visit import end_visit, start_visit
from apps.identity.current_context import (
    CurrentActorError,
    require_current_actor_clinic_roles,
    require_permission,
)
from apps.identity.models import UserClinicRole
from apps.identity.otp import flow_redirect, privileged_totp_required, safe_next_url
from apps.identity.stepup import StepUpRequired
from apps.intake.models import PatientClinicEnrollment
from apps.scheduling.access import AppointmentAccessDeniedError
from apps.scribe.presenter import capture_panel
from apps.tenancy.middleware import HANDLED_REJECTION_ATTR

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, HttpResponseBase

logger = logging.getLogger(__name__)
OK = 200


def continuation(clinic_id: UUID) -> str:
    """Continue authentication without record identifiers or note text in the URL."""
    return reverse("ehr:encounter", kwargs={"clinic_id": clinic_id})


MAX_UNSCHEDULED_PATIENTS = 100


def _episodes(clinic_id: UUID, encounter: Encounter) -> EncounterEpisodes | None:
    """Episodes need ``clinical.read`` scope; without it the panel stays hidden."""
    try:
        return encounter_episodes(clinic_id=clinic_id, encounter_id=encounter.pk)
    except ClinicalAccessDeniedError:
        return None


def _unscheduled_options(clinic_id: UUID) -> list[PatientClinicEnrollment] | None:
    """Offer the unscheduled start only to actors holding its permission."""
    try:
        require_permission("encounter.open_unscheduled", clinic_id=clinic_id)
    except CurrentActorError:
        return None
    return list(
        PatientClinicEnrollment.objects.filter(clinic_id=clinic_id)
        .select_related("patient")
        .order_by("-created_at", "pk")[:MAX_UNSCHEDULED_PATIENTS]
    )


def _editor_session(
    request: HttpRequest, clinic_id: UUID, draft: ClinicalDocumentVersion | None
) -> str:
    """Name this page's editor: a new one, or the one whose save it answers.

    Two tabs must never pass for one editor, so each page load is an editor of
    its own. The page that answers a save takes the place of the page that sent
    it, and goes on with the lock of that one (``apps.ehr.autosave``).
    """
    with contextlib.suppress(ValueError):
        return str(UUID(request.POST.get("editor_session", "")))
    key = f"ehr.editor.{clinic_id}"
    if draft is not None and request.session.get(key, [""])[0] == str(draft.pk):
        # Once: a second tab opened after this one is another editor.
        return str(request.session.pop(key)[1])
    return str(uuid4())


def _context(
    request: HttpRequest, clinic_id: UUID, encounter: Encounter
) -> dict[str, object]:
    """Assemble the current draft, finalized version, lineage and review panel."""
    enrollment_id = enrollment_for_patient(
        clinic_id=clinic_id, patient_id=encounter.patient_id
    )
    if enrollment_id is not None:
        bind_patient_context(
            request,
            clinic_id=clinic_id,
            enrollment_id=enrollment_id,
            encounter_id=encounter.pk,
        )
    versions = list(
        ClinicalDocumentVersion.objects.filter(document__encounter=encounter)
        .select_related("template")
        .order_by("-version")
    )
    draft = next((v for v in versions if v.state == "draft"), None)
    current = next((v for v in versions if v.state == "finalized"), None)
    review = None
    # A direct show reads just the posted encounter, not a previous review
    # selected in this or another tab (it would append a second read audit).
    selected = (
        None
        if request.POST.get("action") == "show"
        else request.session.get(f"ehr.review.{clinic_id}")
    )
    if selected:
        try:
            candidate = view_version(clinic_id=clinic_id, version_id=UUID(selected))
        except (ValueError, ClinicalAccessDeniedError):
            request.session.pop(f"ehr.review.{clinic_id}", None)
        else:
            if candidate.document.encounter_id == encounter.pk:
                review = candidate
    context: dict[str, object] = {
        "clinic_id": clinic_id,
        "enrollment_id": enrollment_id,
        "editor_session": _editor_session(request, clinic_id, draft),
        "episodes": _episodes(clinic_id, encounter),
        "encounter": encounter,
        "capture": capture_panel(
            request, clinic_id=clinic_id, encounter_id=encounter.pk
        ),
        "versions": versions,
        "draft": draft,
        "current": current,
        "review": review,
        "intake_references": EncounterIntakeReference.objects.filter(
            encounter=encounter
        ).select_related("submission__response__template"),
    }
    if draft is not None:
        context["version"] = draft
        context["form"] = DraftForm(draft)
    elif current is not None:
        context["version"] = current
        context["amend_form"] = AmendmentForm(initial={"version_id": current.pk})
    else:
        context["templates"] = (
            SpecialtyTemplate.objects.filter(clinic_id=clinic_id)
            .exclude(
                pk__in=SpecialtyPack.objects.filter(
                    clinic_id=clinic_id, uninstalled_at__isnull=False
                ).values("template_id")
            )
            .order_by("title", "-version")
        )
    return context


def _conflict(
    request: HttpRequest,
    clinic_id: UUID,
    encounter: Encounter,
    error: ClinicalConflictError,
) -> HttpResponse:
    """Render the workspace with the fixed conflict reason; nothing was written."""
    messages_by_reason = {
        "stale_revision": "A versão salva mudou. Reabra a versão atual antes de "
        "alterar ou retificar.",
        "episode_closed": _("The episode is closed and accepts no encounters."),
        "already_linked": _("This encounter already belongs to another episode."),
        "draft_in_progress": "Já existe um rascunho em andamento neste documento.",
        "encounter_closed": "O atendimento está encerrado; novos documentos não "
        "podem ser criados.",
        "missing_required_content": "Preencha todos os campos SOAP antes de finalizar.",
        "copied_blocks_unreviewed": _(
            "Review every copied block at the current revision before finalizing."
        ),
        "precondition_failed": "A versão não está no estado esperado para esta ação.",
    }
    context = _context(request, clinic_id, encounter)
    context["error"] = messages_by_reason.get(
        error.reason_code, messages_by_reason["precondition_failed"]
    )
    return render(request, "ehr/encounter.html", context, status=409)


def _save(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    # The body version id prevents another tab changing the session selection
    # from silently redirecting this write to a different note.
    version_id = UUID(request.POST.get("version_id", ""))
    # Authorship is decided with reads only before the audited read below: a
    # care reader passes view_version but may not write (round-2 B1).
    decide = partial(author_scope, clinic_id=clinic_id, version_id=version_id)
    decide()
    # pinned_read decides authorship again right after the read's audit, so a
    # revocation committed just before it is refused with no viewed audit left.
    version = pinned_read(
        partial(view_version, clinic_id=clinic_id, version_id=version_id), decide
    )
    data = request.POST.copy()
    if data.get("action") == "merge":
        # Explicit merge after a compare: the author saves the combined text
        # over the revision they compared against; a newer save conflicts again.
        data["revision"] = data.get("merge_revision", "")
    form = DraftForm(version, data)
    conflict: dict[str, object] | None = None
    status = 400
    if form.is_valid():
        try:
            record_clinical_note(
                clinic_id=clinic_id,
                version_id=version.pk,
                expected_revision=form.cleaned_data["revision"],
                content=form.content(),
            )
        except ClinicalConflictError:
            form.add_error(
                None,
                _(
                    "The saved version changed. Your changes were not saved. "
                    "Compare below and save the combined version."
                ),
            )
            current = view_version(clinic_id=clinic_id, version_id=version.pk)
            if current.state == "draft":
                conflict = {
                    "current_revision": current.revision,
                    "sections": [
                        {
                            "key": section.section,
                            "label": SECTION_LABELS[section.section],
                            "lines": [
                                {"kind": line.kind, "text": line.text}
                                for line in section.lines
                            ],
                            "theirs": section.theirs,
                        }
                        for section in section_diff(current.soap, form.content())
                    ],
                }
            status = 409
        except DatabaseError:
            # Database exception text may contain SOAP; never include exc_info.
            logger.log(logging.ERROR, "ehr draft save failed; transaction rolled back")
            form.add_error(
                None,
                "Não foi possível salvar. Suas alterações não foram salvas. "
                "Tente novamente.",
            )
            status = 503
        else:
            request.session[key] = str(version.document.encounter_id)
            request.session[f"ehr.editor.{clinic_id}"] = [
                str(version.pk),
                _editor_session(request, clinic_id, None),
            ]
            messages.success(request, "Rascunho salvo.", extra_tags="ehr.saved")
            return redirect(continuation(clinic_id))
    context = _context(request, clinic_id, version.document.encounter)
    context.update(version=version, form=form, unsaved=True, conflict=conflict)
    return render(request, "ehr/encounter.html", context, status=status)


def _leave(request: HttpRequest, clinic_id: UUID, _key: str) -> HttpResponse:
    """Take the goodbye of a page that is left; no page reads the answer."""
    release_draft(
        clinic_id=clinic_id,
        version_id=UUID(request.POST.get("version_id", "")),
        editor_session_id=UUID(request.POST.get("editor_session", "")),
    )
    return HttpResponse(status=204)


def _finalize(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponseBase:
    """Freeze the draft; the service enforces recent step-up and audits denials.

    The service decides authorship and step-up before anything is written, so
    no read audit precedes a refusal; only the conflict page reads the record.
    """
    version_id = UUID(request.POST.get("version_id", ""))
    try:
        finalized = finalize_version(
            clinic_id=clinic_id,
            version_id=version_id,
            expected_revision=int(request.POST.get("revision", "")),
            request=request,
        )
    except StepUpRequired:
        target = safe_next_url(request, continuation(clinic_id))
        response = flow_redirect(request, "identity:step-up", target)
        setattr(response, HANDLED_REJECTION_ATTR, True)
        return response
    except ClinicalConflictError as error:
        version = view_version(clinic_id=clinic_id, version_id=version_id)
        if (
            error.reason_code == "missing_required_content"
            and (form := DraftForm.unfinished(version)).errors
        ):
            context = _context(request, clinic_id, version.document.encounter)
            context.update(version=version, form=form)
            return render(request, "ehr/encounter.html", context, status=409)
        return _conflict(request, clinic_id, version.document.encounter, error)
    request.session[key] = str(finalized.document.encounter_id)
    messages.success(
        request,
        "Versão finalizada. O conteúdo ficou imutável; correções usam retificação.",
        extra_tags="ehr.saved",
    )
    return redirect(continuation(clinic_id))


def _amend(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Open the linked amendment draft; the base version is never overwritten."""
    version_id = UUID(request.POST.get("version_id", ""))
    # Only the encounter's assignee amends; decided before the audited read.
    decide = partial(assignee_scope, clinic_id=clinic_id, version_id=version_id)
    decide()
    version = pinned_read(
        partial(view_version, clinic_id=clinic_id, version_id=version_id), decide
    )
    form = AmendmentForm(request.POST)
    if not form.is_valid():
        context = _context(request, clinic_id, version.document.encounter)
        context.update(version=version, amend_form=form)
        return render(request, "ehr/encounter.html", context, status=400)
    try:
        draft = amend_document(
            clinic_id=clinic_id,
            version_id=version.pk,
            reason=form.cleaned_data["reason"],
        )
    except ClinicalConflictError as error:
        return _conflict(request, clinic_id, version.document.encounter, error)
    request.session[key] = str(draft.document.encounter_id)
    messages.success(
        request,
        "Retificação criada como novo rascunho. A versão anterior foi preservada.",
        extra_tags="ehr.saved",
    )
    return redirect(continuation(clinic_id))


def _discard(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Retire the draft; discarded versions keep metadata and never serve content."""
    version_id = UUID(request.POST.get("version_id", ""))
    decide = partial(author_scope, clinic_id=clinic_id, version_id=version_id)
    decide()
    version = pinned_read(
        partial(view_version, clinic_id=clinic_id, version_id=version_id), decide
    )
    try:
        discard_draft(clinic_id=clinic_id, version_id=version.pk)
    except ClinicalConflictError as error:
        return _conflict(request, clinic_id, version.document.encounter, error)
    request.session[key] = str(version.document.encounter_id)
    messages.success(request, "Rascunho descartado.", extra_tags="ehr.saved")
    return redirect(continuation(clinic_id))


def _close(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Close the encounter only when no live draft remains; retries are safe.

    A closed encounter takes no first note, so closing one without any is asked
    about before. The page's dialog asks; this does it for a page without it.
    """
    encounter = Encounter.objects.filter(
        pk=UUID(request.POST.get("encounter_id", "")), clinic_id=clinic_id
    ).first()
    if encounter is None:
        raise ClinicalAccessDeniedError
    if (
        encounter.state == Encounter.State.OPEN
        and not request.POST.get("without_note")
        and not ClinicalDocumentVersion.objects.filter(document__encounter=encounter)
        .exclude(state="discarded")
        .exists()
    ):
        # The question stands on the record's page, so only its physician gets it.
        encounter = _selected(clinic_id, encounter.pk)
        context = _context(request, clinic_id, encounter)
        context["closing_without_note"] = True
        request.session[key] = str(encounter.pk)
        return render(request, "ehr/encounter.html", context)
    try:
        completed = end_visit(clinic_id=clinic_id, encounter=encounter)
    except ClinicalConflictError as error:
        return _conflict(request, clinic_id, encounter, error)
    request.session[key] = str(encounter.pk)
    if completed:
        messages.success(request, "Atendimento encerrado.", extra_tags="ehr.saved")
    else:
        messages.warning(
            request,
            _(
                "Encounter closed. The assigned physician must review and complete "
                "the visit in the agenda."
            ),
            extra_tags="ehr.pending",
        )
    return redirect(continuation(clinic_id))


def _review(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Select one exact version for the read-only review panel."""
    encounter = Encounter.objects.filter(
        pk=UUID(request.POST.get("encounter_id", "")), clinic_id=clinic_id
    ).first()
    if encounter is None:
        raise ClinicalAccessDeniedError
    version_id = UUID(request.POST.get("version_id", ""))
    # The binding is decided before the audited read: a version of another
    # encounter is refused without a ehr.record.viewed row.
    if not ClinicalDocumentVersion.objects.filter(
        pk=version_id, document__encounter=encounter
    ).exists():
        raise ClinicalAccessDeniedError
    # The authorized read must agree with that binding before the session
    # selects it; a disagreeing version is the same refusal as an unknown one.
    # Only that refusal rolls back to before the read, taking the read's audit
    # with it; the read's own refusals keep their fixed denial record.
    before_read = transaction.savepoint()
    version = view_version(clinic_id=clinic_id, version_id=version_id)
    if version.document.encounter_id != encounter.pk:
        transaction.savepoint_rollback(before_read)
        raise ClinicalAccessDeniedError
    transaction.savepoint_commit(before_read)
    request.session[key] = str(encounter.pk)
    request.session[f"ehr.review.{clinic_id}"] = str(version.pk)
    return redirect(continuation(clinic_id))


def _selected(clinic_id: UUID, encounter_id: UUID) -> Encounter:
    """Resolve one clinic encounter and recheck the actor's current assignment."""
    # Recheck current assignment, including when the appointment was cancelled.
    return resume_encounter(clinic_id=clinic_id, encounter_id=encounter_id)


def _open_unscheduled(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Start a walk-in, phone follow-up or documentation-only encounter."""
    encounter = open_unscheduled_encounter(
        clinic_id=clinic_id,
        enrollment_id=UUID(request.POST.get("enrollment_id", "")),
        reason=request.POST.get("reason", ""),
    )
    request.session[key] = str(encounter.pk)
    return redirect(continuation(clinic_id))


def _episode(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Open, link or close an episode for the posted encounter's patient."""
    encounter = _selected(clinic_id, UUID(request.POST.get("encounter_id", "")))
    action = request.POST.get("action")
    try:
        # A service refusal rolls back with this savepoint, so a late one leaves
        # only the record of the decision taken again below.
        with transaction.atomic():
            if action == "episode_open":
                # One service decides everything before its first write (B1).
                open_episode_for_encounter(
                    clinic_id=clinic_id,
                    encounter_id=encounter.pk,
                    title=request.POST.get("title", ""),
                )
            elif action == "episode_link":
                link_encounter(
                    clinic_id=clinic_id,
                    encounter_id=encounter.pk,
                    episode_id=UUID(request.POST.get("episode_id", "")),
                )
            else:
                close_episode(
                    clinic_id=clinic_id,
                    episode_id=UUID(request.POST.get("episode_id", "")),
                )
    except ClinicalAccessDeniedError:
        # Refused after _selected passed. Authority committed away since then
        # is decided again here, so a late refusal gets exactly the early
        # refusal's response and denial record; a refusal of the posted episode
        # alone stands as the service decided it.
        _selected(clinic_id, encounter.pk)
        raise
    except ValidationError as error:
        context = _context(request, clinic_id, encounter)
        context["episode_error"] = " ".join(error.messages)
        return render(request, "ehr/encounter.html", context, status=400)
    except ClinicalConflictError as error:
        return _conflict(request, clinic_id, encounter, error)
    request.session[key] = str(encounter.pk)
    return redirect(continuation(clinic_id))


def _show(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    """Render the posted encounter in this response; nothing resolves it again.

    A surface that displays one patient (the teleconsult workspace) posts that
    encounter's identifier and receives its record in the same response, so
    the binding validated here is the one rendered: no redirect re-reads the
    shared selection another tab may have moved in between. The selection is
    still updated so the page's own save/finalize continuations resume here.

    Rendering the record is a clinical content read: the version this response
    shows is read through the clinical read service, which authorizes the
    assigned physician and appends ``ehr.record.viewed`` for exactly that
    version, and the content rendered is the one that read returned.
    """
    require_current_actor_clinic_roles(clinic_id, (UserClinicRole.Role.PHYSICIAN,))
    encounter = _selected(clinic_id, UUID(request.POST.get("encounter_id", "")))
    context = _context(request, clinic_id, encounter)
    displayed = context.get("version")
    if isinstance(displayed, ClinicalDocumentVersion):
        version = view_version(clinic_id=clinic_id, version_id=displayed.pk)
        context["version"] = version
        if version.state == "draft":
            context["form"] = DraftForm(version)
    # The selection moves only once every read of this response is decided.
    request.session[key] = str(encounter.pk)
    return render(request, "ehr/encounter.html", context)


def _resume(request: HttpRequest, clinic_id: UUID, key: str) -> HttpResponse:
    require_current_actor_clinic_roles(clinic_id, (UserClinicRole.Role.PHYSICIAN,))
    selected = request.session.get(key)
    if not selected:
        if request.method == "POST":
            raise ClinicalAccessDeniedError
        return render(
            request,
            "ehr/encounter.html",
            {
                "clinic_id": clinic_id,
                "unscheduled_patients": _unscheduled_options(clinic_id),
                "unscheduled_reasons": [
                    {"value": value, "label": _(label)}
                    for value, label in Encounter.UnscheduledReason.choices
                ],
            },
        )
    encounter = _selected(clinic_id, UUID(selected))
    if request.method == "POST":
        if request.POST.get("action") not in RESUME_ACTIONS:
            raise ClinicalAccessDeniedError
        # A refusal inside create_draft after this view's own checks is late;
        # deciding them again leaves exactly an early refusal's record.
        with decided(
            lambda: (
                require_current_actor_clinic_roles(
                    clinic_id, (UserClinicRole.Role.PHYSICIAN,)
                ),
                _selected(clinic_id, encounter.pk),
            )
        ):
            create_draft(
                clinic_id=clinic_id,
                encounter_id=encounter.pk,
                template_id=UUID(request.POST.get("template_id", "")),
            )
        return redirect(continuation(clinic_id))
    context = _context(request, clinic_id, encounter)
    if encounter.state == "closed":
        for message in messages.get_messages(request):
            if "ehr.pending" in message.tags:
                context["error"] = str(message)
    return render(request, "ehr/encounter.html", context)


def _dispatch_post(
    request: HttpRequest, clinic_id: UUID, key: str
) -> HttpResponseBase | None:
    """Route one POST action; ``None`` falls through to the resume handler."""
    action = request.POST.get("action")
    if action == "open":
        opener = start_visit if request.POST.get("start_visit") else open_encounter
        encounter = opener(
            clinic_id=clinic_id,
            appointment_id=UUID(request.POST.get("appointment_id", "")),
        )
        request.session[key] = str(encounter.pk)
        return redirect(continuation(clinic_id))
    if action == "current":
        request.session.pop(f"ehr.review.{clinic_id}", None)
        return redirect(continuation(clinic_id))
    handler = POST_HANDLERS.get(str(action))
    return handler(request, clinic_id, key) if handler else None


POST_HANDLERS: dict[str, Callable[[HttpRequest, UUID, str], HttpResponseBase]] = {
    "save": _save,
    "merge": _save,
    "leave": _leave,
    "open_unscheduled": _open_unscheduled,
    "episode_open": _episode,
    "episode_link": _episode,
    "episode_close": _episode,
    "finalize": _finalize,
    "amend": _amend,
    "discard": _discard,
    "close": _close,
    "review": _review,
    "show": _show,
}
# The session-selected encounter's own action, handled by ``_resume``.
RESUME_ACTIONS: Final = frozenset({"template"})
# Every POST action the workspace routes; the refusal matrix derives from it.
POST_ACTIONS: Final = frozenset(
    {"open", "current", *POST_HANDLERS.keys(), *RESUME_ACTIONS}
)


@never_cache
@privileged_totp_required(continuation)
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def encounter_workspace(request: HttpRequest, clinic_id: UUID) -> HttpResponseBase:
    """Open from an appointment and resume a server-session-selected exact draft."""
    key = f"ehr.encounter.{clinic_id}"
    try:
        if request.method == "POST":
            response = _dispatch_post(request, clinic_id, key)
            if response is not None:
                return response
        return _resume(request, clinic_id, key)
    except (
        ValueError,
        CurrentActorError,
        ClinicalAccessDeniedError,
        AppointmentAccessDeniedError,
    ):
        return render(request, "403.html", status=403)
    except (ClinicalConflictError, ValidationError):
        return render(
            request,
            "ehr/encounter.html",
            {
                "clinic_id": clinic_id,
                "error": "Não foi possível abrir este atendimento. "
                "A consulta deve estar agendada para iniciar um novo registro.",
            },
            status=409,
        )
