"""Staff inbox pages; every state change is an explicit, keyed POST."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from apps.ai.pending_outputs import ai_pending_visible
from apps.comms import inbox_services as services
from apps.comms import suggestions
from apps.comms.inbox_queries import (
    CHANNEL_LABELS,
    PURPOSE_LABELS,
    STATES,
    ConversationView,
    PatientChoice,
    care_team_patients,
    conversation_view,
    is_clinician,
    list_conversations,
    parameters_from,
    parse_uuid,
    search_patient_choices,
    visible_purposes,
)
from apps.comms.inbox_services import (
    InboxAccessDeniedError,
    InboxConflictError,
    InboxRefusedError,
)
from apps.comms.models import Message, QuickReply, TemplateVersion
from apps.core.form_recovery import check_form_owner, form_owner
from apps.identity.current_context import CurrentActorError, current_actor_id
from apps.intake.access import PatientAccessDeniedError
from apps.intake.patient_search import PatientSearchInputError

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, QueryDict

    from apps.ai.pending_outputs import RenderSelection

REFUSED_SEND_PREFIX: Final = "comms_refused_"
REFUSED_SEND_LIMIT: Final = 20
REFUSALS: Final = {
    "window_expired_template_required": _(
        "The WhatsApp 24-hour window has ended. Send an approved template."
    ),
    "template_not_approved": _("This template is not approved by the provider."),
    "template_purpose_mismatch": _(
        "The template does not fit the purpose of the conversation."
    ),
    "template_channel_mismatch": _("The template belongs to another channel."),
    "marketing_requires_template": _(
        "Marketing can only be sent with an approved template."
    ),
    "marketing_opt_in_missing": _("No marketing consent is on record."),
    "patient_not_verified": _("Link the patient through a verified contact first."),
    "conversation_closed": _("The conversation is closed."),
    "channel_purpose_mismatch": _("This channel does not accept that purpose."),
    "invalid_body": _("Review the text or the template parameters."),
    "contact_unverified": _("The patient's contact is not verified."),
    "contact_mismatch": _(
        "This conversation's number is not the patient's verified contact."
    ),
    "already_linked": _("The conversation is already linked to a patient."),
    "not_failed": _("Only a message that failed can be sent again."),
    "stale_revision": _("The conversation changed. Refresh and try again."),
    "idempotency_conflict": _("This send was already made with different content."),
    "ai_unavailable": _("Suggestion unavailable. Continue manually."),
    "ai_not_allowed": _("This message does not allow an automatic suggestion."),
    "ai_dropped": _(
        "The suggestion was discarded because it contained clinical advice."
    ),
    "invalid_scope": _("This channel and purpose cannot start a conversation."),
    "channel_not_configured": _("No provider account is configured for this channel."),
    "link_not_applicable": _("This conversation cannot be linked to a patient."),
    "invalid_state": _("That conversation state is not valid."),
}
# One-shot, server-side return target after a thread action (SC-7): holds only
# the conversation id, never reaches a URL, Location, cookie or browser storage.
REOPEN_SESSION_KEY: Final = "comms.inbox.reopen"
DEFAULT_REFUSAL: Final = _("The action could not be completed.")
OPEN_CHANNELS: Final = ("whatsapp", "email", "sms", "portal")


def _refusal(code: str) -> str:
    return str(REFUSALS.get(code, DEFAULT_REFUSAL))


def _find(
    request: HttpRequest, clinic_id: UUID
) -> tuple[tuple[PatientChoice, ...], str, str]:
    """Run the actor's own patient lookup and return its choices and a notice.

    Clinicians pick from their care team; reception searches the registry by
    exact full name. The search term travels in the POST body, never a URL.
    """
    query = request.POST.get("q", "").strip()
    try:
        clinician = is_clinician(clinic_id)
        if clinician:
            found = care_team_patients(clinic_id, query)
        else:
            found = search_patient_choices(clinic_id, query)
    except PatientSearchInputError:
        return (), gettext("Type at least two letters of the patient's full name."), ""
    except PatientAccessDeniedError:
        return (
            (),
            gettext(
                "Your role cannot search patients here. "
                "Ask reception to link this number."
            ),
            "",
        )
    if not found:
        fallback = "" if clinician else query
        return (), gettext("No patient found for that name."), fallback
    return found, "", ""


def _open_options(clinic_id: UUID) -> dict[str, object]:
    purposes = visible_purposes(clinic_id)
    return {
        "open_channels": tuple(
            (channel, str(CHANNEL_LABELS[channel])) for channel in OPEN_CHANNELS
        ),
        "open_purposes": tuple(
            (purpose, str(PURPOSE_LABELS[purpose])) for purpose in purposes
        ),
    }


def _reopened(request: HttpRequest, clinic_id: UUID) -> HttpResponse | None:
    """Render the thread a just-completed action returns to, once (SC-7).

    The key is popped on the first plain GET, so a second GET or a reload
    shows the list and no action repeats. The list's own refresh never takes
    it. Popping is housekeeping, never a refusal: the id is checked again
    through conversation_view for this clinic, and a malformed, unknown or
    no-longer-visible id renders the list exactly as a missing key does, so
    unknown and foreign ids look identical and nothing sticks.
    """
    if request.method != "GET" or request.headers.get("HX-Target") == (
        "conversation-list"
    ):
        return None
    stored = request.session.pop(REOPEN_SESSION_KEY, None)
    conversation_id = None if stored is None else parse_uuid(str(stored))
    if conversation_id is None:
        return None
    try:
        view = conversation_view(
            clinic_id=clinic_id, conversation_id=conversation_id, now=timezone.now()
        )
    except CurrentActorError:
        return None
    return _page(request, clinic_id, view)


def _list_filters(request: HttpRequest) -> tuple[str, bool, bool]:
    """Return the list filters, closed to known values (SC-7).

    A link names them in its query, the patient search in its body. An unknown
    state falls back to the default, so only a member of STATES reaches the
    query, the page context or any URL built from it.
    """
    chosen = request.POST if request.method == "POST" else request.GET
    state = chosen.get("state", "open")
    return (
        state if state in STATES else "open",
        chosen.get("mine") == "1",
        chosen.get("clinician") == "1",
    )


def _refresh_url(
    clinic_id: UUID, state: str, *, mine: bool, clinician_only: bool
) -> str:
    """Build the list's refresh URL from the validated filters only (SC-7)."""
    filters = {"state": state}
    if mine:
        filters["mine"] = "1"
    if clinician_only:
        filters["clinician"] = "1"
    return f"{reverse('comms:inbox', args=(clinic_id,))}?{urlencode(filters)}"


@require_http_methods(["GET", "POST"])
def inbox(request: HttpRequest, clinic_id: UUID) -> HttpResponse:
    """List the threads this actor may handle; unknown clinics look identical."""
    if check := check_form_owner(request):
        return check
    return _inbox(request, clinic_id)


def _inbox(request: HttpRequest, clinic_id: UUID) -> HttpResponse:
    choices: tuple[PatientChoice, ...] = ()
    registry_query = ""
    notice = ""
    searched = False
    if request.method == "POST":
        action = request.POST.get("action", "")
        if (
            action in ACTIONS
            or action in ("show", "quick_reply")
            or "conversation_id" in request.POST
        ):
            conversation_id = parse_uuid(request.POST.get("conversation_id"))
            if conversation_id is None:
                raise Http404
            return _conversation_post(request, clinic_id, conversation_id)
        try:
            if action == "open":
                opened = services.open_conversation(
                    clinic_id=clinic_id,
                    enrollment_id=parse_uuid(request.POST.get("enrollment_id"))
                    or uuid4(),
                    channel=request.POST.get("channel", ""),
                    purpose=request.POST.get("purpose", ""),
                )
                messages.success(
                    request,
                    gettext("Conversation opened.")
                    if opened.created
                    else gettext("The conversation already exists."),
                )
                # The opened thread renders from this POST; no id reaches a URL.
                return _page(
                    request,
                    clinic_id,
                    conversation_view(
                        clinic_id=clinic_id,
                        conversation_id=opened.conversation_id,
                        now=timezone.now(),
                    ),
                )
            if action == "find_patient":
                choices, notice, registry_query = _find(request, clinic_id)
                searched = True
            else:
                messages.error(request, _refusal("invalid_body"))
        except InboxAccessDeniedError as error:
            raise Http404 from error
        except (InboxRefusedError, InboxConflictError) as error:
            messages.error(request, _refusal(error.code))
            return HttpResponseRedirect(reverse("comms:inbox", args=(clinic_id,)))
    state, mine, clinician_only = _list_filters(request)
    try:
        rows = list_conversations(
            clinic_id=clinic_id,
            state=state,
            mine=mine,
            clinician_only=clinician_only,
        )
    except CurrentActorError as error:
        # Decided before the reopen key is read: a refusal leaves the session
        # untouched (the workspace refusal guard), and a refused actor's key
        # simply stays where it can never be consumed.
        raise Http404 from error
    # Only paths that end in a 200 consume the key: the thread or this list.
    reopened = _reopened(request, clinic_id)
    if reopened is not None:
        return reopened
    refresh_url = _refresh_url(
        clinic_id, state, mine=mine, clinician_only=clinician_only
    )
    return render(
        request,
        "comms/inbox.html",
        {
            "clinic_id": clinic_id,
            "state": state,
            "mine": mine,
            "clinician_only": clinician_only,
            "refresh_url": refresh_url,
            "rows": rows,
            "clinician": is_clinician(clinic_id),
            "choices": choices,
            "choice_notice": notice,
            "registry_query": registry_query,
            "searched": searched,
            "realtime_enabled": settings.REALTIME_ENABLED,
            "realtime_polling": settings.REALTIME_POLLING_FALLBACK,
            **_open_options(clinic_id),
        },
    )


def _revision(post: QueryDict) -> int:
    return int(post.get("expected_revision", "0") or 0)


def _send(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    post = request.POST
    command_id = parse_uuid(post.get("command_id"))
    if not command_id or f"{REFUSED_SEND_PREFIX}{command_id.hex}" in request.COOKIES:
        raise InboxRefusedError(services.Reason.INVALID_BODY)
    template_id = parse_uuid(post.get("template_version_id"))
    template = (
        TemplateVersion.objects.filter(pk=template_id, clinic_id=clinic_id).first()
        if template_id
        else None
    )
    services.send_message(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        command_id=command_id,
        template_version_id=template_id,
        body=None if template_id else post.get("body", ""),
        # The count comes from the stored template, never from the request.
        parameters=(
            parameters_from(post, template.parameter_count) if template else ()
        ),
    )
    return gettext("Message queued for sending.")


def _retry(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    del conversation_id
    services.retry_message(
        clinic_id=clinic_id,
        message_id=parse_uuid(request.POST.get("message_id")) or uuid4(),
        command_id=parse_uuid(request.POST.get("command_id")) or uuid4(),
    )
    return gettext("Resend queued.")


def _reconcile(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    del conversation_id
    services.reconcile_message_attempts(
        clinic_id=clinic_id,
        message_id=parse_uuid(request.POST.get("message_id")) or uuid4(),
        current_operation_id=None
        if request.POST.get("operation_id") == "none"
        else parse_uuid(request.POST.get("operation_id")) or uuid4(),
    )
    return gettext("Current attempt recorded. Nothing was sent.")


def _assign(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    services.assign_conversation(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        assignee_id=current_actor_id()
        if request.POST.get("assignee") == "me"
        else None,
        expected_revision=_revision(request.POST),
    )
    return gettext("Assignment updated.")


def _state(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    services.set_conversation_state(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        state=request.POST.get("state", ""),
        expected_revision=_revision(request.POST),
    )
    return gettext("Status updated.")


def _note(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    command_id = parse_uuid(request.POST.get("command_id"))
    if not command_id and "command_id" in request.POST:
        raise InboxRefusedError(services.Reason.INVALID_BODY)
    services.save_internal_note(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        body=request.POST.get("body", ""),
        command_id=command_id or uuid4(),
    )
    return gettext("Internal note saved.")


def _link(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    services.link_conversation_to_patient(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        enrollment_id=parse_uuid(request.POST.get("enrollment_id")) or uuid4(),
        expected_revision=_revision(request.POST),
        promote_to_care=request.POST.get("promote") == "1",
    )
    return gettext("Patient linked through a verified contact.")


def _clear(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    services.clear_clinician_flag(
        clinic_id=clinic_id,
        conversation_id=conversation_id,
        expected_revision=_revision(request.POST),
    )
    return gettext("Question taken by the clinical team.")


def _suggest(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    del request
    suggestions.request_suggestion(clinic_id=clinic_id, conversation_id=conversation_id)
    return gettext("Suggestion ready for review. Nothing was sent.")


def _use(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    del conversation_id
    suggestions.use_suggestion(
        clinic_id=clinic_id,
        suggestion_id=parse_uuid(request.POST.get("suggestion_id")) or uuid4(),
        command_id=parse_uuid(request.POST.get("command_id")) or uuid4(),
        body=request.POST.get("body", ""),
    )
    return gettext("Reviewed message queued for sending.")


def _discard(request: HttpRequest, clinic_id: UUID, conversation_id: UUID) -> str:
    del conversation_id
    suggestions.discard_suggestion(
        clinic_id=clinic_id,
        suggestion_id=parse_uuid(request.POST.get("suggestion_id")) or uuid4(),
    )
    return gettext("Suggestion discarded.")


ACTIONS: Final[dict[str, Callable[[HttpRequest, UUID, UUID], str]]] = {
    "send": _send,
    "retry": _retry,
    "reconcile": _reconcile,
    "assign": _assign,
    "state": _state,
    "note": _note,
    "link": _link,
    "clear_clinician": _clear,
    "suggest": _suggest,
    "use_suggestion": _use,
    "discard_suggestion": _discard,
}


def _handle(
    request: HttpRequest, clinic_id: UUID, conversation_id: UUID, action: str
) -> str:
    """Apply one named POST action and return the confirmation text."""
    handler = ACTIONS.get(action)
    if handler is None:
        raise InboxRefusedError(services.Reason.INVALID_BODY)
    return handler(request, clinic_id, conversation_id)


def _page(
    request: HttpRequest,
    clinic_id: UUID,
    view: ConversationView,
    extra: dict[str, object] | None = None,
) -> HttpResponse:
    """Render the checked pending reply alongside the ordinary thread."""
    conversation = view.conversation
    clinician = is_clinician(clinic_id)
    selector = view.suggestion_key
    context = {
        "clinic_id": clinic_id,
        "view": view,
        "form_owner": form_owner(request.user.pk),
        # Django calls this once per rendered command field, not once per page.
        "command_id": uuid4,
        "clinician": clinician,
        "can_link": conversation.enrollment_id is None
        and conversation.purpose != "marketing"
        and conversation.channel != "portal",
        "choices": (),
        "choice_notice": "",
        "searched": False,
        "prefill": "",
        "contacts_url": reverse("intake:patient-contacts", args=(clinic_id,)),
        "realtime_enabled": settings.REALTIME_ENABLED,
        "realtime_polling": settings.REALTIME_POLLING_FALLBACK,
        **(extra or {}),
    }

    def project(batch: RenderSelection) -> HttpResponse:
        context["suggested_reply"] = view.project_reply(batch)
        return render(request, "comms/conversation.html", context)

    return ai_pending_visible(
        (selector,) if selector is not None else (), project, clinic_id=clinic_id
    )


def _quick_reply_text(
    request: HttpRequest, clinic_id: UUID, view: ConversationView
) -> str:
    """Return the chosen snippet of this thread's purpose; the human reviews it."""
    if view.conversation.needs_clinician:
        raise InboxRefusedError(services.Reason.AI_NOT_ALLOWED)
    reply = QuickReply.objects.filter(
        pk=parse_uuid(request.POST.get("quick_reply_id")) or uuid4(),
        clinic_id=clinic_id,
        purpose=view.conversation.purpose,
        active=True,
    ).first()
    return "" if reply is None else str(reply.body)


def _spend_send(
    request: HttpRequest, response: HttpResponse, conversation_id: UUID
) -> None:
    """Separate cookies keep overlapping answers from replacing each other."""
    command_id = parse_uuid(request.POST.get("command_id"))
    if command_id is None:
        return
    # A command that has its message in this conversation goes on answering with it.
    if Message.objects.filter(
        conversation_id=conversation_id, command_id=command_id
    ).exists():
        return
    name = f"{REFUSED_SEND_PREFIX}{command_id.hex}"
    if name in request.COOKIES:
        return
    # Equal-path cookies normally arrive oldest first. Trim any excess left
    # by simultaneous refusals as well. Never echo arbitrary cookie names.
    previous = [
        key
        for key in request.COOKIES
        if re.fullmatch(rf"{REFUSED_SEND_PREFIX}[0-9a-f]{{32}}", key)
    ]
    for expired in [*previous, name][:-REFUSED_SEND_LIMIT]:
        response.delete_cookie(
            expired, path=request.path, samesite=settings.SESSION_COOKIE_SAMESITE
        )
    response.set_cookie(
        name,
        "1",
        max_age=settings.SESSION_COOKIE_AGE,
        path=request.path,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite=settings.SESSION_COOKIE_SAMESITE,
    )


def _refused_page(
    request: HttpRequest,
    clinic_id: UUID,
    view: ConversationView,
    action: str,
    code: str,
) -> HttpResponse:
    """Return the error and any template parameters for this response only."""
    post = request.POST
    extra: dict[str, object] = {"refusal": _refusal(code)}
    if action != "send":
        return _page(request, clinic_id, view, extra)
    if template := parse_uuid(post.get("template_version_id")):
        extra["correctable"] = view.conversation.state != "closed" and any(
            choice.template.pk == template for choice in view.templates
        )
        extra["parameters"] = {
            k[1:]: v for k, v in post.items() if k.startswith("p") and k[1:].isdecimal()
        }
    response = _page(request, clinic_id, view, extra)
    _spend_send(request, response, view.conversation.pk)
    return response


def _conversation_post(
    request: HttpRequest, clinic_id: UUID, conversation_id: UUID
) -> HttpResponse:
    """Show or act on the thread selected in the POST body (SC-7).

    The thread id never appears in a URL, a redirect or the history cache:
    the page and its refreshes post back to the inbox with a hidden id.
    Refused text stays in the POST response only. Completed commands redirect
    to the id-free inbox and return once through REOPEN_SESSION_KEY.
    """
    action = (
        "quick_reply"
        if "quick_reply_id" in request.POST
        else request.POST.get("action", "")
    )
    visible = False
    try:
        view = conversation_view(
            clinic_id=clinic_id, conversation_id=conversation_id, now=timezone.now()
        )
        # Written only after the access check: a denial never touches the session.
        visible = True
        if action == "show":
            return _page(request, clinic_id, view)
        if action == "find_patient":
            choices, notice, registry_query = _find(request, clinic_id)
            return _page(
                request,
                clinic_id,
                view,
                {
                    "choices": choices,
                    "choice_notice": notice,
                    "registry_query": registry_query,
                    "searched": True,
                },
            )
        if action == "quick_reply":
            return _page(
                request,
                clinic_id,
                view,
                {"prefill": _quick_reply_text(request, clinic_id, view)},
            )
        confirmation = _handle(request, clinic_id, conversation_id, action)
    except CurrentActorError as error:
        raise Http404 from error
    except (InboxRefusedError, InboxConflictError) as error:
        if visible and action in {"send", "note", "quick_reply"}:
            return _refused_page(request, clinic_id, view, action, error.code)
        outcome = (False, _refusal(error.code))
    except ValueError:
        outcome = (False, str(DEFAULT_REFUSAL))
    else:
        outcome = (True, confirmation)
    return _return_to_inbox(
        request,
        clinic_id,
        action,
        reopen_id=conversation_id if visible else None,
        outcome=outcome,
    )


def _return_to_inbox(
    request: HttpRequest,
    clinic_id: UUID,
    action: str,
    *,
    reopen_id: UUID | None,
    outcome: tuple[bool, str],
) -> HttpResponse:
    confirmed, notice = outcome
    owner_command = "X-Form-Owner" in request.headers and action in {"send", "note"}
    # A rejected recovery command must not reopen the thread or queue a
    # success/error flash into a session the refusal is meant to leave alone.
    if owner_command and not confirmed:
        return HttpResponse(status=403)
    messages.add_message(
        request, messages.SUCCESS if confirmed else messages.ERROR, notice
    )
    if reopen_id is not None:
        request.session[REOPEN_SESSION_KEY] = str(reopen_id)
    return (
        HttpResponse(status=204, headers={"HX-Redirect": request.path})
        if owner_command
        else HttpResponseRedirect(reverse("comms:inbox", args=(clinic_id,)))
    )
