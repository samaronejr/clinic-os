"""Staff entry points of the inbox on real PostgreSQL: pages, link, start, replies."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.comms import inbox_services as services
from apps.comms.inbox_queries import mask_address
from apps.comms.inbox_views import REOPEN_SESSION_KEY
from apps.comms.models import (
    Conversation,
    IntegrationOperation,
    InternalNote,
    Message,
    QuickReply,
)
from apps.identity.models import CareTeamMembership
from apps.identity.sessions import RotationSafeSessionMiddleware
from apps.intake.contacts import save_contact_destination, verify_contact
from apps.intake.models import PatientClinicEnrollment
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext, pgettext

from comms.support import CONTACT, InboxWorld, inbox_account, manager_of
from comms.test_inbox import _approved_template, _dispatch_pending, _send
from core.test_navigation import _client_for
from core.test_navigation import _post as _nav_post
from ehr.longitudinal_support import chart_world
from ehr.test_autosave import as_actor
from identity.permission_support import owner_context
from patient_http_support import receptionist_client, verified_physician_client
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from django.http import HttpRequest, HttpResponse
    from django.http.response import HttpResponseBase
    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)
FOUND = 302
NOT_FOUND = 404
OK = 200


@pytest.fixture
def world(rbac_graph: RbacGraph, settings: SettingsWrapper) -> InboxWorld:
    return inbox_account(rbac_graph, settings)


@pytest.fixture(autouse=True)
def clinic_manager(rbac_graph: RbacGraph) -> UUID:
    return manager_of(rbac_graph)


def _inbox(graph: RbacGraph) -> str:
    return f"/clinics/{graph.clinic_a}/messages/"


@dataclass(frozen=True)
class Thread:
    """A thread selected by conversation_id in the inbox POST body (SC-7)."""

    url: str
    conversation_id: UUID

    def body(self, data: Mapping[str, object]) -> dict[str, object]:
        return {**data, "conversation_id": str(self.conversation_id)}


def _thread(graph: RbacGraph) -> tuple[Conversation, Thread]:
    with owner_context(graph.organization_a):
        conversation = Conversation.objects.get()
    return conversation, Thread(_inbox(graph), conversation.pk)


def _get(client: Client, url: str) -> str:
    with runtime_role():
        response = client.get(url)
    assert response.status_code == OK
    return response.content.decode()


def _post(client: Client, url: str, data: dict[str, object], *, status: int) -> str:
    with runtime_role():
        response = client.post(url, data)
    assert response.status_code == status
    return response.content.decode()


def _show(client: Client, thread: Thread) -> str:
    return _post(client, thread.url, thread.body({"action": "show"}), status=OK)


def _patient(graph: RbacGraph, *, verified: bool) -> tuple[UUID, str]:
    """A charted patient whose WhatsApp contact is the inbound number."""
    chart = chart_world(graph)
    with as_actor(graph, manager_of(graph)):
        save_contact_destination(
            clinic_id=graph.clinic_a,
            enrollment_id=chart.enrollment,
            channel="whatsapp",
            destination=f"+{CONTACT}",
            expected_version=None,
        )
        if verified:
            verify_contact(
                clinic_id=graph.clinic_a,
                enrollment_id=chart.enrollment,
                channel="whatsapp",
                expected_version=1,
            )
        name = str(
            PatientClinicEnrollment.objects.get(pk=chart.enrollment).patient.full_name
        )
    return chart.enrollment, name


def test_both_pages_subscribe_to_the_messages_topic_and_refetch_their_region(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    client, _ = receptionist_client(graph)
    _, thread = _thread(graph)
    topic = f'data-realtime-topic="clinic:{graph.clinic_a}:messages"'
    trigger = 'hx-trigger="rt:messages from:body, rt:poll from:body"'
    for html, region in (
        (_get(client, _inbox(graph)), "conversation-list"),
        (_show(client, thread), "thread-region"),
    ):
        assert topic in html
        assert f'id="{region}"' in html
        assert trigger in html
        # The element that carries the trigger stays put and only its children
        # are swapped: htmx binds a swapped-in element's trigger after its settle
        # delay, and a hint that lands in that gap would be lost.
        assert f'hx-select="#{region} &gt; *" hx-swap="innerHTML"' in html
        assert "data-realtime-unavailable" in html
    # The composer sits outside the refreshed region, so typed text survives.
    html = _show(client, thread)
    assert html.index('name="body"') > html.index('hx-select="#thread-region &gt; *"')
    assert html.index("</div>", html.index('id="thread-region"')) < html.index(
        'name="body"'
    )


def test_page_copy_comes_from_the_catalog(world: InboxWorld) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    client, _ = receptionist_client(graph)
    _, thread = _thread(graph)
    html = _show(client, thread)
    for msgid in ("Service window", "Internal notes", "Link to a patient"):
        assert gettext(msgid) in html
        assert gettext(msgid) != msgid
        assert f">{msgid}<" not in html
    assert pgettext("inbox", "Send") in html
    assert pgettext("delivery state", "Queued") not in html
    listing = _get(client, _inbox(graph))
    assert gettext("Start a conversation") in listing
    assert pgettext("inbox filter", "Pending") in listing


def test_contacts_show_the_channel_and_only_the_same_four_digits(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Posso tomar o remédio?"))
    client, _ = receptionist_client(graph)
    _, thread = _thread(graph)
    with CaptureQueriesContext(connection) as listing:
        inbox = _get(client, thread.url)
    with CaptureQueriesContext(connection) as selected:
        page = _show(client, thread)
    assert (len(listing), len(selected)) == (43, 44)
    for html in (inbox, page):
        assert f"WhatsApp final {CONTACT[-4:]}" in html
        assert CONTACT not in html
        assert "••••" not in html
        assert gettext("Unassigned") in html
        assert html.count("data-work-start") == 1
    assert mask_address("sms", CONTACT) == f"SMS final {CONTACT[-4:]}"
    assert mask_address("email", "test@example.invalid") == "t***@example.invalid"
    assert 'class="table-row--error"' in inbox
    assert page.index('id="clinical-flag"') < page.index('id="reply-body"')
    warning = gettext(
        "This text seems to involve clinical advice. Do not reply with clinical "
        "advice or use an automatic suggestion; wait for a professional."
    )
    assert warning in page.split('id="clinical-flag"')[1].split("</section>")[0]
    assert 'value="suggest"' not in page
    assert "data-suggestion=" not in page


def test_the_listed_folder_and_narrowing_filter_are_current(
    world: InboxWorld,
) -> None:
    client, _ = receptionist_client(world.graph)
    listing = _filters(_get(client, _inbox(world.graph)))
    assert 'href="?state=open" aria-current="page"' in listing
    assert listing.count("aria-current=") == 1
    mine = _filters(_get(client, f"{_inbox(world.graph)}?state=pending&mine=1"))
    assert 'href="?state=pending" aria-current="true"' in mine
    assert 'href="?state=pending&amp;mine=1" aria-current="page"' in mine
    assert mine.count("aria-current=") == 2


def test_a_patient_search_keeps_the_listed_folder_and_filter(
    world: InboxWorld,
) -> None:
    client, _ = receptionist_client(world.graph)
    url = _inbox(world.graph)
    page = _get(client, f"{url}?state=pending&mine=1")
    form = page.split('value="find_patient"', 1)[1].split("</form>", 1)[0]
    sent = dict(re.findall(r'type="hidden" name="(\w+)" value="(\w+)"', form))
    assert sent == {"state": "pending", "mine": "1"}
    found = _post(client, url, {"action": "find_patient", "q": "x", **sent}, status=OK)
    assert _filters(found) == _filters(page)
    assert f'hx-get="{url}?state=pending&amp;mine=1"' in found


def _filters(html: str) -> str:
    """Return only the folder and filter row, not the shell navigation."""
    return html.split('class="actions messages-filters"', 1)[1].split("</nav>", 1)[0]


def test_reception_finds_a_patient_and_links_the_verified_number(
    world: InboxWorld,
) -> None:
    graph = world.graph
    enrollment, name = _patient(graph, verified=True)
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    found = _post(
        client,
        thread.url,
        thread.body({"action": "find_patient", "q": name}),
        status=OK,
    )
    assert name in found
    assert f'name="enrollment_id" value="{enrollment}"' in found
    assert gettext("Check or verify the contact") in found
    link = {
        "action": "link",
        "enrollment_id": str(enrollment),
        "expected_revision": conversation.revision,
    }
    with runtime_role():
        redirected = client.post(thread.url, thread.body(link))
    assert redirected.status_code == FOUND
    page = _show(client, thread)
    assert gettext("Patient linked through a verified contact.") in page
    assert _thread(graph)[0].enrollment_id == enrollment
    booking = f"/scheduling/clinics/{graph.clinic_a}/appointments/new/"
    assert f'action="{booking}"' not in found
    form = page.split(f'action="{booking}"', 1)[1].split("</form>", 1)[0]
    assert 'name="mode" value="prepare"' in form
    assert f'name="enrollment_id" value="{enrollment}"' in form
    assert "conversation_id" not in form
    with runtime_role():
        opened = client.post(booking, {"mode": "prepare", "enrollment_id": enrollment})
    assert opened.status_code == OK
    assert name in opened.content.decode()


def test_an_unverified_contact_is_refused_and_offers_verification(
    world: InboxWorld,
) -> None:
    graph = world.graph
    enrollment, name = _patient(graph, verified=False)
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    found = _post(
        client,
        thread.url,
        thread.body({"action": "find_patient", "q": name}),
        status=OK,
    )
    assert gettext("Check or verify the contact") in found
    with runtime_role():
        client.post(
            thread.url,
            thread.body(
                {
                    "action": "link",
                    "enrollment_id": str(enrollment),
                    "expected_revision": conversation.revision,
                }
            ),
        )
    page = _show(client, thread)
    assert gettext("The patient's contact is not verified.") in page
    assert _thread(graph)[0].enrollment_id is None


def test_the_patient_lookup_names_its_failures(world: InboxWorld) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    short = _post(
        client, thread.url, thread.body({"action": "find_patient", "q": "x"}), status=OK
    )
    assert gettext("Type at least two letters of the patient's full name.") in short
    none = _post(
        client,
        thread.url,
        thread.body({"action": "find_patient", "q": "Ninguem Sintetico"}),
        status=OK,
    )
    assert gettext("No patient found for that name.") in none
    assert 'href="#patient-query"' in none
    start = _post(
        client,
        thread.url,
        {"action": "find_patient", "q": "Ninguem Sintetico"},
        status=OK,
    )
    for page in (none, start):
        action = f"/intake/clinics/{graph.clinic_a}/patients/"
        opening = f'<form method="post" action="{action}" autocomplete="off">'
        fallback = page.split(opening, 1)[1].split("</form>", 1)[0]
        assert 'name="csrfmiddlewaretoken"' in fallback
        assert 'name="q" value="Ninguem Sintetico"' in fallback
        assert "Buscar “Ninguem Sintetico” em Pacientes" in fallback
        assert "Ninguem Sintetico" not in page.replace(fallback, "")
    assert 'href="#start-query"' in start


def test_a_role_without_registry_search_is_told_to_ask_reception(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    # A scheduler handles the inbox but holds no registry search.
    client, _ = _client_for(graph, "scheduler")
    refused = _nav_post(
        client,
        thread.url,
        {
            "action": "find_patient",
            "q": "Sintetico",
            "conversation_id": str(thread.conversation_id),
        },
    )
    assert refused.status_code == OK
    assert (
        gettext(
            "Your role cannot search patients here. Ask reception to link this number."
        )
        in refused.content.decode()
    )


def test_start_a_conversation_from_a_found_patient(world: InboxWorld) -> None:
    graph = world.graph
    enrollment, name = _patient(graph, verified=True)
    client, _ = receptionist_client(graph)
    url = _inbox(graph)
    found = _post(client, url, {"action": "find_patient", "q": name}, status=OK)
    assert name in found
    assert gettext("Start conversation") in found
    with runtime_role():
        started = client.post(
            url,
            {
                "action": "open",
                "enrollment_id": str(enrollment),
                "channel": "whatsapp",
                "purpose": "transactional",
            },
        )
    # The opened thread renders from the POST itself (SC-7): no id in a redirect.
    assert started.status_code == OK
    assert "Location" not in started
    conversation, _ = _thread(graph)
    assert (conversation.purpose, conversation.enrollment_id) == (
        "transactional",
        enrollment,
    )
    assert (
        f'name="conversation_id" value="{conversation.pk}"' in started.content.decode()
    )
    # The same start again returns the live thread instead of a second one.
    with runtime_role():
        again = client.post(
            url,
            {
                "action": "open",
                "enrollment_id": str(enrollment),
                "channel": "whatsapp",
                "purpose": "transactional",
            },
        )
    assert again.status_code == OK
    with owner_context(graph.organization_a):
        assert Conversation.objects.count() == 1


def test_a_start_for_an_unknown_patient_or_action_changes_nothing(
    world: InboxWorld,
) -> None:
    graph = world.graph
    client, _ = receptionist_client(graph)
    url = _inbox(graph)
    _post(
        client,
        url,
        {
            "action": "open",
            "enrollment_id": str(uuid4()),
            "channel": "whatsapp",
            "purpose": "transactional",
        },
        status=NOT_FOUND,
    )
    with runtime_role():
        refused = client.post(url, {"action": "nonsense"})
    assert refused.status_code == OK
    assert gettext("Review the text or the template parameters.") in (
        refused.content.decode()
    )
    with owner_context(graph.organization_a):
        assert Conversation.objects.count() == 0


def test_a_refused_start_returns_to_the_list_with_the_reason(
    world: InboxWorld,
) -> None:
    graph = world.graph
    enrollment, _ = _patient(graph, verified=True)
    client, _ = receptionist_client(graph)
    with runtime_role():
        refused = client.post(
            _inbox(graph),
            {
                "action": "open",
                "enrollment_id": str(enrollment),
                "channel": "carrier-pigeon",
                "purpose": "transactional",
            },
        )
    assert refused.status_code == FOUND
    page = _get(client, _inbox(graph))
    assert gettext("This channel and purpose cannot start a conversation.") in page


def test_a_clinician_starts_a_care_thread_from_the_care_team(
    world: InboxWorld,
) -> None:
    graph = world.graph
    enrollment, name = _patient(graph, verified=True)
    with owner_context(graph.organization_a):
        CareTeamMembership.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            patient_enrollment_id=enrollment,
            user_id=graph.physician,
            role="physician",
            valid_from=timezone.now() - timedelta(days=1),
        )
    client = verified_physician_client(graph)
    url = _inbox(graph)
    found = _post(client, url, {"action": "find_patient", "q": ""}, status=OK)
    assert name in found
    assert pgettext("conversation purpose", "Care") in found
    narrowed = _post(client, url, {"action": "find_patient", "q": "zzz"}, status=OK)
    assert name not in narrowed
    with runtime_role():
        started = client.post(
            url,
            {
                "action": "open",
                "enrollment_id": str(enrollment),
                "channel": "whatsapp",
                "purpose": "care",
            },
        )
    # The started care thread renders from the POST itself (SC-7): no
    # redirect, no Location, and the page is that thread, selected in its body.
    assert started.status_code == OK
    assert "Location" not in started
    conversation, thread = _thread(graph)
    assert (conversation.purpose, conversation.enrollment_id) == ("care", enrollment)
    shown = started.content.decode()
    assert gettext("Conversation opened.") in shown
    assert f'name="conversation_id" value="{conversation.pk}"' in shown
    assert name in shown
    # Reception cannot open the care thread the clinician started.
    reception, _ = receptionist_client(graph)
    with runtime_role():
        shown_denial = reception.post(thread.url, thread.body({"action": "show"}))
    assert shown_denial.status_code == NOT_FOUND
    # A return target stored for a thread this actor cannot see is consumed as
    # housekeeping: the GET is reception's ordinary list, exactly as for an
    # unknown id, with nothing of the care thread in it, and the key is gone.
    plain = _get(reception, thread.url)
    session = reception.session
    session[REOPEN_SESSION_KEY] = str(conversation.pk)
    session.save()
    listed = _get(reception, thread.url)
    assert 'id="conversation-list"' in listed
    assert 'id="thread-region"' not in listed
    assert name not in listed
    assert str(conversation.pk) not in listed
    assert listed.count("<tr") == plain.count("<tr")
    assert REOPEN_SESSION_KEY not in reception.session
    assert name in _show(client, thread)


def test_a_clinician_without_a_care_team_sees_no_patients(world: InboxWorld) -> None:
    graph = world.graph
    _patient(graph, verified=True)
    client = verified_physician_client(graph)
    found = _post(client, _inbox(graph), {"action": "find_patient", "q": ""}, status=OK)
    assert gettext("No patient found for that name.") in found


def test_quick_replies_fill_the_composer_and_send_nothing(world: InboxWorld) -> None:
    graph = world.graph
    with as_actor(graph, manager_of(graph)):
        services.create_quick_reply(
            clinic_id=graph.clinic_a,
            title="Horário",
            body="Atendemos das 8h às 18h.",
            purpose="transactional",
        )
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    page = _show(client, thread)
    assert "data-quick-replies" in page
    assert "Horário" in page
    with owner_context(graph.organization_a):
        reply = QuickReply.objects.get()
    filled = _post(
        client,
        thread.url,
        thread.body({"action": "quick_reply", "quick_reply_id": str(reply.pk)}),
        status=OK,
    )
    assert ">Atendemos das 8h às 18h.</textarea>" in filled
    foreign = _post(
        client,
        thread.url,
        thread.body({"action": "quick_reply", "quick_reply_id": str(uuid4())}),
        status=OK,
    )
    assert "Atendemos" not in foreign
    world.receive(world.message_body(text="Posso tomar o remédio?"))
    stale = _post(
        client,
        thread.url,
        thread.body(
            {
                "action": "send",
                "command_id": str(uuid4()),
                "quick_reply_id": str(reply.pk),
                "body": "Vou verificar.",
            }
        ),
        status=OK,
    )
    assert 'id="clinical-flag"' in stale
    assert "Atendemos" not in stale
    assert "Vou verificar.</textarea>" in stale
    assert not any(key.startswith("comms_refused_") for key in client.cookies)
    assert gettext("This message does not allow an automatic suggestion.") in stale
    with owner_context(graph.organization_a):
        assert not Message.objects.filter(direction="out").exists()


def test_quick_replies_are_hidden_when_free_text_is_not_allowed(
    world: InboxWorld,
) -> None:
    graph = world.graph
    with as_actor(graph, manager_of(graph)):
        services.create_quick_reply(
            clinic_id=graph.clinic_a,
            title="Horário",
            body="Atendemos das 8h às 18h.",
            purpose="transactional",
        )
    old = timezone.now() - timedelta(hours=25)
    with owner_context(graph.organization_a):
        Conversation.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            provider_account_id=world.account,
            channel="whatsapp",
            purpose="transactional",
            contact_fingerprint=uuid4().hex + uuid4().hex,
            contact_address="+5511999990888",
            last_inbound_at=old,
            last_activity_at=old,
        )
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    page = _show(client, thread)
    assert "data-quick-replies" not in page
    assert 'data-window="closed"' in page
    assert 'id="reply-title"' not in page


@pytest.mark.parametrize(("action", "limit"), [("send", 4096), ("note", 4000)])
def test_a_refused_text_is_only_in_its_own_field(
    world: InboxWorld, action: str, limit: int
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    text = "</textarea> & " + "X" * limit
    field = "reply-body" if action == "send" else "note-body"
    data = thread.body({"action": action, "body": text, "command_id": str(uuid4())})
    for _attempt in range(2):
        page = _post(client, thread.url, data, status=OK)
        assert page.count(escape(text)) == 1
        assert escape(text) in page.split(f'id="{field}"')[1].split("</textarea>")[0]
        assert f'href="#{field}"' in page
        assert page.index("data-focus-error") < page.index('id="thread-region"')
        assert text not in str(dict(client.session))
        assert REOPEN_SESSION_KEY not in client.session
    with owner_context(graph.organization_a):
        assert not Message.objects.filter(direction="out").exists()
        assert not InternalNote.objects.exists()


def test_note_retry_checks_the_actor_and_reuses_only_an_identical_write(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    marker = _show(client, thread).split('data-form-owner="')[1].split('"')[0]
    headers = {"X-Form-Owner": marker}
    data = thread.body(
        {"action": "note", "body": "Texto sintético.", "command_id": str(uuid4())}
    )
    other = verified_physician_client(graph)
    with runtime_role():
        assert other.get(thread.url, headers=headers).status_code == 403
        assert other.post(thread.url, data, headers=headers).status_code == 403
        token = client.get(thread.url, headers=headers)
        assert token.status_code == 204
        assert token["X-CSRFToken"]
        assert "no-store" in token["Cache-Control"]
        unknown = client.post(
            thread.url, {**data, "conversation_id": str(uuid4())}, headers=headers
        )
        assert unknown.status_code == NOT_FOUND
        assert "HX-Redirect" not in unknown
        for _attempt in range(2):
            assert client.post(thread.url, data, headers=headers).status_code == 204
        refused = client.post(
            thread.url, {**data, "body": "Outro texto."}, headers=headers
        )
    assert refused.status_code == OK
    assert gettext("This send was already made with different content.") in (
        refused.content.decode()
    )
    with owner_context(graph.organization_a):
        assert InternalNote.objects.get().body == data["body"]


def test_recovered_send_cannot_reuse_an_outbox_retry_key(world: InboxWorld) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    message = _send(graph, thread.conversation_id, body="Resposta sintética").message_id
    reference = _dispatch_pending(graph, message)
    assert (
        world.receive(
            world.status_body(provider_message_id=reference, status="failed")
        ).accepted
        == 1
    )

    client, _ = receptionist_client(graph)
    html = _show(client, thread)
    retry = html.split('name="action" value="retry"', 1)[1].split("</form>", 1)[0]
    key = retry.split('name="command_id" value="', 1)[1].split('"', 1)[0]
    owner = html.split('data-form-owner="', 1)[1].split('"', 1)[0]
    with runtime_role():
        retried = client.post(
            thread.url,
            thread.body(
                {"action": "retry", "message_id": str(message), "command_id": key}
            ),
        )
        assert retried.status_code == 302
        assert client.get(thread.url).status_code == OK
        # This is a consumed outbox key, not the original message's command id.
        refused = client.post(
            thread.url,
            thread.body(
                {"action": "send", "command_id": key, "body": "Outra resposta"}
            ),
            headers={"X-Form-Owner": owner},
        )
    assert refused.status_code == 403
    assert "HX-Redirect" not in refused
    assert not refused.content
    assert REOPEN_SESSION_KEY not in client.session
    with owner_context(graph.organization_a):
        assert list(
            Message.objects.filter(direction="out").values_list("pk", flat=True)
        ) == [message]
        assert IntegrationOperation.objects.filter(subject_id=message).count() == 2


def test_closed_while_typing_returns_unsent_text_without_a_send_action(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    with as_actor(graph, manager_of(graph)):
        services.set_conversation_state(
            clinic_id=graph.clinic_a,
            conversation_id=conversation.pk,
            state="closed",
            expected_revision=conversation.revision,
        )
    text = "Ainda não enviado."
    data = thread.body({"action": "send", "body": text, "command_id": str(uuid4())})
    page = _post(client, thread.url, data, status=OK)
    assert gettext("The conversation is closed.") in page
    assert f"{text}</textarea>" in page
    assert 'href="#reply-body"' in page
    assert 'value="send"' not in page
    assert 'id="reply-title"' not in page
    assert text not in _show(client, thread)
    with as_actor(graph, manager_of(graph)):
        services.set_conversation_state(
            clinic_id=graph.clinic_a,
            conversation_id=conversation.pk,
            state="open",
            expected_revision=conversation.revision + 1,
        )
    for _ in range(2):
        replay = _post(client, thread.url, data, status=OK)
        assert f"{text}</textarea>" in replay
        assert 'href="#reply-body"' in replay
    with owner_context(graph.organization_a):
        assert not Message.objects.filter(direction="out").exists()
    key = str(data["command_id"]).replace("-", "")
    assert client.cookies[f"comms_refused_{key}"].value == "1"


@pytest.mark.parametrize("other", ["state", "send"])
@pytest.mark.parametrize("refusal_last", [False, True])
def test_overlapping_answers_keep_each_refused_send(
    world: InboxWorld,
    monkeypatch: pytest.MonkeyPatch,
    other: str,
    *,
    refusal_last: bool,
) -> None:
    graph = world.graph
    client, _ = receptionist_client(graph)
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    world.receive(world.message_body(text="Qual o horário?", sender="5511999990002"))
    with owner_context(graph.organization_a):
        second = Conversation.objects.exclude(pk=conversation.pk).get()
    _get(client, thread.url)

    def move(state: str, revision: int) -> None:
        with as_actor(graph, manager_of(graph)):
            services.set_conversation_state(
                clinic_id=graph.clinic_a,
                conversation_id=conversation.pk,
                state=state,
                expected_revision=revision,
            )

    move("closed", conversation.revision)
    refused = thread.body(
        {"action": "send", "body": "Ainda não enviado.", "command_id": str(uuid4())}
    )
    concurrent: dict[str, object] = {
        "action": "state",
        "conversation_id": str(second.pk),
        "state": "pending",
        "expected_revision": second.revision,
    }
    if other == "send":
        concurrent = {**refused, "body": "Outro texto.", "command_id": str(uuid4())}
    first, last = (concurrent, refused) if refusal_last else (refused, concurrent)
    parked, release = Event(), Event()
    save = RotationSafeSessionMiddleware.process_response

    def hold(
        middleware: RotationSafeSessionMiddleware,
        request: HttpRequest,
        response: HttpResponse,
    ) -> HttpResponse:
        if "X-Hold" in request.headers:
            parked.set()
            assert release.wait(timeout=30)
        return save(middleware, request, response)

    monkeypatch.setattr(RotationSafeSessionMiddleware, "process_response", hold)

    def delayed_answer() -> HttpResponseBase:
        tab = Client()
        tab.cookies.update(client.cookies)
        try:
            with runtime_role():
                return tab.post(thread.url, last, headers={"X-Hold": "1"})
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(delayed_answer)
        try:
            assert parked.wait(timeout=30)
            status = FOUND if first["action"] == "state" else OK
            _post(client, thread.url, first, status=status)
        finally:
            release.set()
        answer = late.result(timeout=30)
    assert answer.status_code == (FOUND if last["action"] == "state" else OK)
    # One browser applies Set-Cookie from both responses in arrival order.
    client.cookies.update(answer.cookies)
    move("open", conversation.revision + 1)
    with runtime_role():
        replays = [
            client.post(thread.url, data).status_code
            for data in (first, last)
            if data["action"] == "send"
        ]
    with owner_context(graph.organization_a):
        queued = Message.objects.filter(direction="out").count()
    assert (replays, queued) == ([OK, OK] if other == "send" else [OK], 0)


def test_correcting_a_refused_reply_keeps_send_idempotent(world: InboxWorld) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    data = thread.body({"action": "send", "body": "   ", "command_id": str(uuid4())})
    refused = _post(client, thread.url, data, status=OK)
    assert 'href="#reply-body"' in refused
    form = refused.split('class="free-reply"')[1].split("</form>")[0]
    key = form.split('name="command_id" value="')[1].split('"')[0]
    assert key != data["command_id"]
    data["command_id"] = key
    data["body"] = "Atendemos das 8h às 18h."
    for _attempt in range(2):
        _post(client, thread.url, data, status=FOUND)
    with owner_context(graph.organization_a):
        assert Message.objects.get(direction="out").body == data["body"]


def test_a_sent_reply_stays_sent_after_its_command_is_refused_for_another_text(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    first = thread.body(
        {"action": "send", "body": "Das 8h às 18h.", "command_id": str(uuid4())}
    )
    _post(client, thread.url, first, status=FOUND)
    refused = _post(client, thread.url, {**first, "body": "Outro texto."}, status=OK)
    assert gettext("This send was already made with different content.") in refused
    _post(client, thread.url, first, status=FOUND)
    assert not any(name.startswith("comms_refused_") for name in client.cookies)
    with owner_context(graph.organization_a):
        assert Message.objects.get(direction="out").body == first["body"]


def test_a_message_of_another_conversation_never_excuses_a_refused_send(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    world.receive(world.message_body(text="Qual o horário?", sender="5511999990002"))
    with owner_context(graph.organization_a):
        other = Conversation.objects.exclude(pk=conversation.pk).get()
    client, _ = receptionist_client(graph)
    key = uuid4()
    sent = thread.body(
        {"action": "send", "body": "Das 8h às 18h.", "command_id": str(key)}
    )
    _post(client, thread.url, sent, status=FOUND)
    _post(client, thread.url, {**sent, "conversation_id": str(other.pk)}, status=OK)
    assert client.cookies[f"comms_refused_{key.hex}"].value == "1"
    with owner_context(graph.organization_a):
        assert Message.objects.get(direction="out").conversation_id == conversation.pk


def test_refused_send_history_is_bounded_and_contains_only_ids(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    keys = [uuid4().hex for _ in range(21)]
    for key in keys:
        data = thread.body({"action": "send", "body": " ", "command_id": key})
        # Preserve creation order instead of the test client's alphabetical sort.
        cookies = "; ".join(f"{c.key}={c.coded_value}" for c in client.cookies.values())
        with runtime_role():
            response = client.post(thread.url, data, HTTP_COOKIE=cookies)
        assert response.status_code == OK
    expired = client.cookies.pop(f"comms_refused_{keys[0]}")
    assert expired["max-age"] == 0
    assert expired["path"] == thread.url
    assert {
        name: cookie.value
        for name, cookie in client.cookies.items()
        if name.startswith("comms_refused_")
    } == {f"comms_refused_{key}": "1" for key in keys[-20:]}


def test_only_a_checked_send_sets_an_inbox_cookie_without_saving_the_session(
    world: InboxWorld, settings: SettingsWrapper
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    _, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    _show(client, thread)
    settings.SESSION_COOKIE_SECURE = True
    settings.SESSION_COOKIE_SAMESITE = "Strict"
    settings.SESSION_COOKIE_AGE = 600
    key = uuid4()
    data = thread.body({"action": "send", "body": " ", "command_id": str(key).upper()})
    before = dict(client.session)
    with runtime_role():
        denied = client.post(thread.url, {**data, "conversation_id": str(uuid4())})
        malformed = client.post(thread.url, {**data, "command_id": "not a UUID"})
        refused = client.post(thread.url, data)
    assert denied.status_code == NOT_FOUND
    assert malformed.status_code == refused.status_code == OK
    for response in (denied, malformed, refused):
        assert settings.SESSION_COOKIE_NAME not in response.cookies
        assert not response.wsgi_request.session.modified
    assert dict(client.session) == before
    for response in (denied, malformed):
        assert not any(k.startswith("comms_refused_") for k in response.cookies)
    marker = refused.cookies[f"comms_refused_{key.hex}"]
    assert marker.value == "1"
    assert marker["path"] == thread.url
    assert marker["domain"] == ""
    assert marker["max-age"] == 600
    assert marker["httponly"]
    assert marker["secure"]
    assert marker["samesite"] == "Strict"


def test_refused_template_links_correctable_fields_and_returns_unavailable_values(
    world: InboxWorld,
) -> None:
    graph = world.graph
    world.receive(world.message_body(text="Qual o horário?"))
    conversation, thread = _thread(graph)
    client, _ = receptionist_client(graph)
    template = _approved_template(graph, category="utility", purpose="transactional")
    text = "Ana & Bia"
    data = thread.body(
        {
            "action": "send",
            "template_version_id": str(template),
            "command_id": str(uuid4()),
            "p1": text,
            "p2": "",
        }
    )
    correctable = _post(client, thread.url, data, status=OK)
    key = str(data["command_id"]).replace("-", "")
    assert f"comms_refused_{key}" in client.cookies
    assert f'value="{escape(text)}"' in correctable
    assert f'href="#param-{template}-2"' in correctable
    with as_actor(graph, manager_of(graph)):
        services.set_conversation_state(
            clinic_id=graph.clinic_a,
            conversation_id=conversation.pk,
            state="closed",
            expected_revision=conversation.revision,
        )
    data.update(command_id=str(uuid4()), p2="13:15")
    closed = _post(client, thread.url, data, status=OK)
    summary = closed.split("data-focus-error")[1].split("</div>")[0]
    assert escape(text) in summary
    assert "13:15" in summary
    assert 'value="send"' not in closed
    assert text not in str(dict(client.session))
    with owner_context(graph.organization_a):
        assert not Message.objects.filter(direction="out").exists()
