"""Real-browser inbox journeys: reply, outage, hostile deliveries and entry points.

Beyond the reply and delivery paths it covers the staff entry points: live updates
through the realtime hint, linking a verified number to a patient, starting a care
thread from the care team and quick replies. ``inbox.webm`` records the happy path.
The portal journey (todo 50) has reception start a portal thread, the patient read
the accepted message and reply on a phone-width page while the staff thread updates
live, then meet the closed thread and a tampered selector.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg
import pytest
from django.utils.translation import gettext, ngettext, pgettext
from playwright.sync_api import expect

from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._live_press import hold_answer, press_once
from renewal.browser._live_record import contact_on
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    go_back_settled,
    goto_settled,
    reload_settled,
    wait_for_document,
)
from renewal.browser._onboarding import sign_out
from renewal.browser._page_wait import wait_for_js
from renewal.browser._protected import decrypt
from renewal.browser._teleconsult import register_physician
from renewal.browser.a11y_support import AXE_URL, check_page
from renewal.browser.engines import full_page_screenshot, selected_engine
from renewal.browser.evaluation_storage import (
    observe_storage,
    register_storage_observer,
)
from renewal.browser.messages_support import (
    CONTACT,
    add_care_team,
    count,
    grant_messages,
    latest_enrollment,
    latest_operation,
    message_body,
    run_worker,
    seed_expired_thread,
    seed_provider,
    seed_quick_reply,
    status_body,
)
from renewal.browser.support_managers import seed_ai_admin, seed_manager
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_contacts import _open_contacts, _save_destination, _verify
from renewal.browser.test_passkeys import _organization_admin
from renewal.browser.test_patient_access import _redeem, _watch_errors
from renewal.browser.test_portal import (
    ALL_OPERATIONS,
    _context,
    _expire_sessions,
    _grant,
    _no_browser_storage,
    _seed,
    _small_targets,
)
from renewal.browser.test_retention import sign_in_manager
from renewal.browser.test_staff_intake import REGISTER, REGISTER_LINK
from renewal.front_desk_fixture import seed_environment

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Page, Request, Route, StorageState

    from renewal.browser.messages_support import Provider

__all__ = ("availability_staff",)
OK = 200
FOUND = 302
FORBIDDEN = 403
NOT_FOUND = 404
CONFLICT = 409
ADMINISTRATIVE = "Qual o horário de funcionamento?"
CLINICAL = "Posso tomar o remédio com café?"


def _capture(page: Page, root: Path, state: str, width: int) -> None:
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    page.emulate_media(reduced_motion="reduce")
    full_page_screenshot(page, directory / f"{state}-{width}.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def _accessibility(page: Page, base: str, root: Path, width: int) -> None:
    check_page(page, base, root, f"messages-{width}")
    page.emulate_media(forced_colors="active", reduced_motion="reduce")
    for reflow_width in (640, 320):
        page.set_viewport_size({"width": reflow_width, "height": 900})
        _capture(page, root, f"reflow-from-{width}", reflow_width)


def _inbox(staff: dict[str, str], base: str) -> str:
    return f"{base}/clinics/{staff['clinic_a']}/messages/"


SETTLED_JS = (
    "!document.querySelector('.htmx-request, .htmx-settling, .htmx-added,"
    ' [aria-busy="true"]\')'
)
LIVE_STATES = re.compile("connected|denied|offline")


def _settle_live_region(page: Page) -> None:
    """Wait until the realtime client has decided and the region stopped swapping.

    On load the client either connects or is refused, and each outcome refetches
    the region once; a click that lands during that swap hits a replaced node.
    """
    expect(page.locator("[data-realtime-topic]")).to_have_attribute(
        "data-realtime-state", LIVE_STATES
    )
    wait_for_js(page, SETTLED_JS)


@contextmanager
def _reconnects(page: Page) -> Iterator[None]:
    """Wait out the refetches a session saved in another window causes here.

    Signing in again on the same account revokes its live
    streams. The page then asks for a new ticket and swaps its region twice, on the
    revocation and once connected. Firefox drops a native submit whose form is
    replaced before the navigation starts, so the next press must come after both.
    """
    expect(page.locator("[data-realtime-topic]")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and urlsplit(response.url).path == "/rt/stream"
        )
    ) as ticket:
        yield
    assert ticket.value.ok
    _settle_live_region(page)


def _open_thread(
    page: Page, *, contact: str | None = None, conversation: str | None = None
) -> None:
    """Open a thread from the list through its POST "Open" button.

    The contact picks the row by its masked number, the conversation by its
    data-conversation attribute (DOM only, never a URL: SC-7).

    The list and the thread each swap their live region in once more after load. A
    press that lands on the old node and is released on its replacement activates
    nothing, while Playwright, which checks the hit target on the first event only,
    reports the click done; so the list settles before the click and the thread
    before returning, ready for the caller's next click into its region.
    """
    _settle_live_region(page)
    if conversation:
        rows = page.locator(f'tr[data-conversation="{conversation}"]')
    else:
        rows = page.locator("tr[data-conversation]")
    row = rows.filter(has_text=contact).first if contact else rows.first
    opener = row.get_by_role("button", name=pgettext("inbox action", "Open"))
    expect(opener).to_be_visible()
    click_to_navigate(opener)
    expect(page.locator("[data-conversation][data-purpose]")).to_be_visible()
    _settle_live_region(page)


def _reload_thread(page: Page) -> None:
    """Show the open thread again, as the browser's reload used to.

    A thread is selected in a POST body (SC-7), so reloading the inbox URL
    shows the list; this reopens the same thread by its data-conversation.
    """
    conversation = page.locator("[data-conversation][data-purpose]").get_attribute(
        "data-conversation"
    )
    assert conversation
    goto_settled(page, page.url.split("?", 1)[0])
    _open_thread(page, conversation=conversation)


def _reply(page: Page, text: str) -> None:
    page.locator("#reply-body").fill(text)
    click_to_navigate(
        page.get_by_role("button", name=pgettext("inbox", "Send"), exact=True)
    )
    expect(
        page.get_by_role("status").filter(
            has_text=gettext("Message queued for sending.")
        )
    ).to_be_visible()


def _close_elsewhere(page: Page, inbox: str) -> None:
    peer = page.context.new_page()
    goto_settled(peer, inbox)
    _open_thread(peer)
    click_to_navigate(peer.locator('button[name="state"][value="closed"]'))


@pytest.mark.parametrize("ending", ["logout", "revoked", "other", "closed"])
def test_keep_text_after_access_ends(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    ending: str,
) -> None:
    page, base, staff = renewal_page, renewal_base_url, availability_staff
    provider = seed_provider(staff)
    assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
    manager = seed_manager(staff)
    if ending == "revoked":
        sign_in_manager(page, base, staff, manager)
    else:
        _sign_in_receptionist(page, base, staff)
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    draft = "Vou confirmar com a equipe."
    page.locator("#reply-body").fill(draft)
    if ending == "closed":
        _close_elsewhere(page, _inbox(staff, base))
        page.locator("#free-reply button").click()
        expect(page.locator("[data-conversation]")).to_have_count(0)
        expect(page.locator("textarea")).to_have_value(draft)
        expect(page.locator("[data-retry-form]")).to_be_hidden()
        expect(page.get_by_role("heading")).to_have_text(
            gettext("The conversation changed. Refresh and try again.")
        )
        assert not _outgoing(provider)
        return
    if ending == "revoked":
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant',%s,true)",
                [staff["organization"]],
            )
            revoked = conn.execute(
                "UPDATE clinic_app.identity_userclinicrole SET revoked_at=now() "
                "WHERE user_id=%s AND clinic_id=%s",
                [manager["id"], staff["clinic_a"]],
            )
            assert revoked.rowcount == 1
    else:
        sign_out(page.context.new_page(), base)
    page.locator("#free-reply button").click()
    expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
    expect(page.locator("textarea")).to_have_value(draft)
    expect(page.locator("textarea")).to_have_attribute("autocomplete", "off")
    expect(page.locator(".nav, [data-conversation], input")).to_have_count(0)
    assert ADMINISTRATIVE not in page.content()
    assert count(provider, "comms_message", "direction='out'") == 0
    if ending == "revoked":
        return
    with page.context.expect_page() as tab:
        page.get_by_role("link", name="Entrar de novo").click()
    retry = page.get_by_role("button", name="Tentar de novo")
    if ending == "other":
        sign_in_manager(tab.value, base, staff, manager)
        retry.click()
        expect(page.get_by_text("Outra pessoa", exact=False)).to_be_visible()
        expect(page.locator("textarea")).to_have_value(draft)
        assert count(provider, "comms_message", "direction='out'") == 0
    else:
        _sign_in_receptionist(tab.value, base, staff)
        click_to_navigate(retry)
        expect(page.locator(".thread__item--out")).to_contain_text(draft)
        assert count(provider, "comms_message", "direction='out'") == 1


def _outgoing(provider: Provider) -> list[bytes | None]:
    staff = provider.staff
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        rows = conn.execute(
            "SELECT body FROM clinic_app.comms_message "
            "WHERE direction='out' AND created_at >= %s ORDER BY created_at",
            [provider.since],
        ).fetchall()
        return [decrypt(conn, "comms.message.body", row[0]) for row in rows]


def _hold_reply(page: Page, inbox: str) -> list[bool]:
    locked: list[bool] = []

    def hold(route: Route) -> None:
        response = route.fetch(max_redirects=0)
        locked.append(
            not page.locator("#reply-body").is_editable()
            and page.locator("#note-body").is_editable()
        )
        route.fulfill(response=response)

    page.route(inbox, hold, times=1)
    return locked


@pytest.fixture
def prepared_reply(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> Iterator[tuple[Page, Provider, str, str]]:
    staff, base = availability_staff, renewal_base_url
    browser = renewal_page.context.browser
    assert browser is not None
    provider = seed_provider(staff)
    quick = "Trecho da clínica"
    slot = _template_parameter(staff)
    title = f"Trecho {uuid4().hex[:8]}"
    seed_quick_reply(staff, title, quick)
    with browser.new_context(service_workers="block") as context:
        page = context.new_page()
        assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
        _sign_in_receptionist(page, base, staff)
        inbox = _inbox(staff, base)
        goto_settled(page, inbox)
        _open_thread(page)
        click_to_navigate(page.get_by_role("button", name=title))
        _settle_live_region(page)
        expect(page.locator("#reply-body")).to_have_value(quick)
        yield page, provider, f"{quick} 🙂", slot


def _refuse_empty_template(
    page: Page, provider: Provider, slot: str, draft: str, private: str
) -> None:
    form = page.locator("form").filter(has=page.locator(f"#{slot}"))
    key = page.locator("#free-reply [name=command_id]").input_value()
    form.get_by_role("button").click()
    expect(page.locator("[data-focus-error]")).to_be_visible()
    assert not _outgoing(provider)
    assert count(provider, "comms_internalnote") == 0
    expect(page.locator("#note-body")).to_have_value(private)
    expect(page.locator("#reply-body")).to_have_value(draft)
    expect(page.locator("#free-reply [name=command_id]")).to_have_value(key)
    expect(form.locator("[data-focus-error]")).to_be_focused()


def _send_next_template(
    page: Page, provider: Provider, slot: str, draft: str, private: str
) -> None:
    field = page.locator(f"#{slot}")
    expect(field).to_have_value("Maria")
    form = page.locator("form").filter(has=field)
    expect(page.locator("#reply-body")).to_have_value("")
    expect(form.locator("[data-focus-error]")).to_be_visible()
    with page.expect_response(
        lambda res: res.url == page.url and res.request.method == "POST"
    ) as result:
        form.get_by_role("button").click()
    assert _outgoing(provider) == [draft.encode(), "Olá Maria.".encode()]
    assert result.value.status == 204
    expect(field).to_have_value("")
    expect(form.locator("[data-focus-error]")).to_have_count(0)
    expect(page.locator("#note-body")).to_have_value(private)
    assert count(provider, "comms_internalnote") == 0


@pytest.mark.parametrize("ending", ["untouched", "server", "slow", "slow_expiry"])
def test_keep_text_second_draft(
    prepared_reply: tuple[Page, Provider, str, str], renewal_base_url: str, ending: str
) -> None:
    page, provider, draft, slot = prepared_reply
    staff, base = provider.staff, renewal_base_url
    inbox = _inbox(staff, base)
    reply, note = page.locator("#reply-body"), page.locator("#note-body")
    if ending != "untouched":
        reply.fill(draft)
    private = "Nota que não deve ser enviada"
    note.fill(private)
    send = page.locator("#free-reply button")
    if ending in {"untouched", "slow_expiry"}:
        sign_out(page.context.new_page(), base)
        locked = _hold_reply(page, inbox) if ending == "slow_expiry" else []
        send.click()
        expect(page.locator("[data-conversation], .nav, input")).to_have_count(0)
        assert not _outgoing(provider)
        assert count(provider, "comms_internalnote") == 0
        if ending == "slow_expiry":
            assert locked == [True]
        copies = page.get_by_role("textbox")
        if ending == "untouched":
            expect(copies).to_have_count(1)
            expect(copies).to_have_value(private)
            return
        expect(copies).to_have_count(2)
        expect(copies.first).to_have_value(draft)
        expect(copies.last).to_have_value(private)
        _sign_in_receptionist(page.context.new_page(), base, staff)
        page.get_by_role("button", name="Tentar de novo").click()
        expect(page.get_by_role("status")).to_contain_text("Mensagem enviada")
        expect(copies).to_have_count(1)
        expect(copies).to_have_value(private)
        assert count(provider, "comms_internalnote") == 0
        assert _outgoing(provider) == [draft.encode()]
    elif ending == "server":
        page.route(inbox, lambda route: route.fulfill(status=500), times=1)
        send.click()
        expect(reply).to_have_value(draft)
        assert not _outgoing(provider)
        expect(page.locator("#free-reply [role=alert]")).to_contain_text(
            "sem enviar duas vezes"
        )
        expect(reply).to_be_editable()
        _refuse_empty_template(page, provider, slot, draft, private)
    else:
        _refuse_empty_template(page, provider, slot, draft, private)
        page.locator(f"#{slot}").fill("Maria")
        locked = _hold_reply(page, inbox)
        with page.expect_response(lambda res: res.url == inbox and bool(locked)):
            send.click()
        assert _outgoing(provider) == [draft.encode()]
        assert locked == [True]
        expect(note).to_have_value(private)
        _send_next_template(page, provider, slot, draft, private)


def _template_parameter(staff: dict[str, str]) -> str:
    template = uuid4()
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.comms_templateversion "
            "(id,organization_id,clinic_id,channel,name,language,version,category,"
            "purpose,body,parameter_count,content_digest,approval_status,"
            "approval_changed_at,created_by_id,created_at) VALUES "
            "(%s,%s,%s,'whatsapp',%s,'pt_BR',1,'utility','transactional',"
            "'Olá {{1}}.',1,%s,'approved',now(),%s,now())",
            [
                template,
                staff["organization"],
                staff["clinic_a"],
                f"teste_{template.hex}",
                "0" * 64,
                staff["receptionist_id"],
            ],
        )
    return f"param-{template}-1"


@pytest.mark.parametrize("field", ["reply-body", "note-body", "template"])
def test_keep_text_on_lost_answer(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    field: str,
) -> None:
    base, staff = renewal_base_url, availability_staff
    provider = seed_provider(staff)
    if field == "template":
        field = _template_parameter(staff)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(service_workers="block") as context:
        page = context.new_page()
        assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
        _sign_in_receptionist(page, base, staff)
        inbox = _inbox(staff, base)
        goto_settled(page, inbox)
        _open_thread(page)
        draft = "Texto sintético sem confirmação."
        editor = page.locator(f"#{field}")
        editor.fill(draft)
        form = page.locator("form").filter(has=editor)
        submit = form.get_by_role("button")
        page.route(inbox, lambda route: route.abort(), times=1)
        submit.click()
        expect(form.get_by_role("alert")).to_contain_text("Sem conexão")
        expect(editor).to_have_value(draft)

        def drop_receipt(route: Route) -> None:
            assert route.fetch(max_redirects=0).status in {204, 302}
            route.abort()

        page.route(inbox, drop_receipt, times=1)
        with page.expect_event("requestfailed", predicate=lambda req: req.url == inbox):
            submit.click()
        expect(editor).to_have_value(draft)
        click_to_navigate(submit)
        if field != "note-body":
            assert count(provider, "comms_message", "direction='out'") == 1
        else:
            assert count(provider, "comms_internalnote") == 1


def _open_start(page: Page) -> None:
    panel = page.locator("[data-start-panel]")
    expect(panel).to_be_visible()
    expect(panel.locator("#start-query")).to_be_hidden()
    panel.locator("summary").click()
    expect(panel.locator("#start-query")).to_be_visible()


def _check_messages_layout(page: Page) -> None:
    _settle_live_region(page)
    expect(page.locator("tr[data-conversation][data-work-start]")).to_have_count(1)
    row = page.locator("tr[data-conversation]").first
    expect(row).to_contain_text(gettext("Unassigned"))
    expect(row.locator(".badge--error svg")).to_be_visible()
    expect(page.locator("main")).not_to_contain_text("••••")
    assert_work_starts(page)
    assert_reflows(page)
    _open_thread(page)
    expect(page.locator("[data-message][data-work-start]")).to_have_count(1)
    expect(page.locator("#thread-region #reply-body")).to_have_count(0)
    expect(page.locator("main")).not_to_contain_text("••••")
    assert_work_starts(page)
    assert_reflows(page)


def _check_authors(page: Page) -> None:
    original = page.viewport_size
    assert original is not None
    patient = page.locator(".thread__item--in").first
    team = page.locator(".thread__item--out").first
    expect(patient).to_contain_text(gettext("Patient"))
    expect(team).to_contain_text(pgettext("message sender", "Team"))
    try:
        for width in (1280, 375, 320):
            page.set_viewport_size({"width": width, "height": 812})
            left = patient.bounding_box()
            right = team.bounding_box()
            track = page.locator(".thread").bounding_box()
            assert left is not None
            assert right is not None
            assert track is not None
            assert left["x"] == pytest.approx(track["x"], abs=1)
            assert right["x"] + right["width"] == pytest.approx(
                track["x"] + track["width"], abs=1
            )
            assert left["x"] < right["x"]
    finally:
        page.set_viewport_size(original)


def test_messages_start_with_the_first_contact_and_first_message(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    staff, base, page = availability_staff, renewal_base_url, renewal_page
    provider = seed_provider(staff)
    assert provider.deliver(page, base, message_body(CLINICAL)).ok
    assert provider.deliver(page, base, message_body("W" * 4000)).ok
    _sign_in_receptionist(page, base, staff)
    goto_settled(page, _inbox(staff, base))
    _check_messages_layout(page)
    expect(page.locator(".thread__body").last).to_have_text("W" * 4000)
    expect(page.locator("#clinical-flag")).to_be_visible()
    instruction = page.locator("#clinical-flag + p")
    instruction.scroll_into_view_if_needed()
    assert assert_seen(instruction) == [
        gettext(
            "This text seems to involve clinical advice. Do not reply with clinical "
            "advice or use an automatic suggestion; wait for a professional."
        )
    ]
    ownership = page.locator(".thread-ownership")
    ownership.scroll_into_view_if_needed()
    assert gettext("Unassigned") in assert_seen(ownership)[0]
    expect(page.locator("[data-suggestion], [data-quick-replies]")).to_have_count(0)
    _reply(page, "Encaminhamos sua pergunta para a equipe.")
    _settle_live_region(page)
    _check_authors(page)


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_inbound_to_assignment_to_reply_to_delivery(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    provider = seed_provider(staff)
    first = provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE))
    assert first.status == OK
    assert first.json() == {"accepted": 1, "duplicates": 0, "ignored": 0}
    _sign_in_receptionist(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    context = browser.new_context(
        storage_state=renewal_page.context.storage_state(),
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": width, "height": 900},
        record_video_dir=str(directory / "video") if width == 1280 else None,
    )
    page = context.new_page()
    try:
        response = goto_settled(page, _inbox(staff, base))
        assert response is not None
        assert response.status == OK
        expect(page.get_by_role("heading", level=1)).to_have_text(gettext("Messages"))
        expect(page.locator("tr[data-conversation]")).to_have_count(1)
        _capture(page, root, "inbox-list", width)
        _open_thread(page)
        expect(page.locator(".thread__item--in")).to_contain_text(ADMINISTRATIVE)
        expect(page.locator('[data-window="open"]')).to_be_visible()
        click_to_navigate(page.get_by_role("button", name=gettext("Assign to me")))
        expect(
            page.get_by_role("status").filter(has_text=gettext("Assignment updated."))
        ).to_be_visible()
        _reply(page, "Atendemos das 8h às 18h, de segunda a sexta.")
        sent = page.locator(".thread__item--out")
        expect(sent).to_have_attribute("data-state", "queued")
        expect(sent).to_contain_text(pgettext("delivery state", "Queued"))
        _capture(page, root, "queued", width)
        operation, _ = latest_operation(staff)
        assert run_worker(staff, operation, "sent", directory) == ["succeeded"]
        _reload_thread(page)
        expect(page.locator(".thread__item--out")).to_have_attribute(
            "data-state", "sent"
        )
        _, reference = latest_operation(staff)
        assert reference == f"synthetic:whatsapp:{operation}"
        # Sent is not delivered: only the authenticated provider status says so.
        delivered = provider.deliver(
            renewal_page, base, status_body(reference, "delivered")
        )
        assert delivered.status == OK
        assert provider.deliver(
            renewal_page, base, status_body(reference, "delivered")
        ).json() == {"accepted": 0, "duplicates": 1, "ignored": 0}
        _reload_thread(page)
        expect(page.locator(".thread__item--out")).to_have_attribute(
            "data-state", "delivered"
        )
        _capture(page, root, "delivered", width)
        _accessibility(page, base, root, width)
    finally:
        context.close()
        if page.video is not None:
            movie = directory / "inbox.webm"
            page.video.save_as(movie)
            movie.chmod(0o600)


def test_provider_down_shows_not_sent_and_recovery_never_duplicates(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    _sign_in_receptionist(renewal_page, base, staff)
    page = renewal_page
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    _reply(page, "Atendemos das 8h às 18h.")
    first_operation, _ = latest_operation(staff)
    outcomes = run_worker(staff, first_operation, "fail", directory)
    assert outcomes[-1] == "failed"
    assert "succeeded" not in outcomes
    _reload_thread(page)
    _settle_live_region(page)
    expect(page.locator(".thread__item--out")).to_have_attribute("data-state", "failed")
    expect(page.locator(".thread__item--out")).to_contain_text(
        pgettext("delivery state", "Not sent")
    )
    _check_authors(page)
    _capture(page, root, "not-sent", 1280)
    retry = page.get_by_role("button", name=gettext("Try sending again"))
    expect(retry).to_be_visible()
    click_to_navigate(retry)
    expect(
        page.get_by_role("status").filter(has_text=gettext("Resend queued."))
    ).to_be_visible()
    second_operation, reference = latest_operation(staff)
    assert second_operation != first_operation
    assert reference is None
    assert run_worker(staff, second_operation, "sent", directory) == ["succeeded"]
    _reload_thread(page)
    # One message in the thread, two operations as evidence, one provider reference.
    expect(page.locator(".thread__item--out")).to_have_count(1)
    expect(page.locator(".thread__item--out")).to_have_attribute("data-state", "sent")
    assert count(provider, "comms_message", "direction='out'") == 1
    assert (
        count(
            provider,
            "comms_integrationoperation",
            "subject_type='comms.message' AND provider_reference IS NOT NULL",
        )
        == 1
    )


def test_hostile_deliveries_and_clinical_text_change_nothing(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    provider = seed_provider(staff)
    page = renewal_page
    body = message_body(ADMINISTRATIVE, event="wamid.REPLAY")
    forged = provider.deliver(page, base, body, forged=True)
    assert forged.status == FORBIDDEN
    assert count(provider, "comms_conversation") == 0
    foreign = provider.deliver(
        page, base, message_body(ADMINISTRATIVE, phone="999999999999999")
    )
    assert foreign.json() == {"accepted": 0, "duplicates": 0, "ignored": 1}
    assert count(provider, "comms_conversation") == 0
    stuffed = json.dumps(
        {**json.loads(body), "clinic_id": "00000000-0000-4000-8000-000000000001"}
    ).encode()
    assert provider.deliver(page, base, stuffed).json()["accepted"] == 1
    assert provider.deliver(page, base, stuffed).json()["duplicates"] == 1
    assert count(provider, "comms_conversation") == 1
    assert (
        count(provider, "comms_conversation", f"clinic_id='{staff['clinic_a']}'") == 1
    )
    assert count(provider, "comms_message", "direction='in'") == 1
    clinical = provider.deliver(
        page, base, message_body(CLINICAL, event="wamid.CLINICAL")
    )
    assert clinical.json()["accepted"] == 1
    _sign_in_receptionist(page, base, staff)
    goto_settled(page, _inbox(staff, base))
    expect(page.locator("tr[data-conversation]")).to_have_count(1)
    row = page.locator("tr[data-conversation]").first
    expect(row).to_contain_text(gettext("Clinical question"))
    _open_thread(page)
    expect(
        page.get_by_role(
            "heading", name=gettext("Question forwarded to the clinical team")
        )
    ).to_be_visible()
    expect(
        page.get_by_role("button", name=gettext("Ask for a suggested reply"))
    ).to_have_count(0)
    _capture(page, root, "clinical-flag", 1280)


def test_expired_window_offers_no_free_text(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    provider = seed_provider(staff)
    conversation = seed_expired_thread(staff, provider)
    _sign_in_receptionist(renewal_page, base, staff)
    page = renewal_page
    goto_settled(page, _inbox(staff, base))
    _open_thread(page, conversation=str(conversation))
    expect(page.locator('[data-window="closed"]')).to_be_visible()
    expect(page.locator("#reply-body")).to_have_count(0)
    expect(
        page.get_by_role("button", name=pgettext("inbox", "Send"), exact=True)
    ).to_have_count(0)
    _capture(page, root, "window-expired", 1280)


def _register_patient(
    page: Page,
    base: str,
    staff: dict[str, str],
    name: str,
    *,
    confirm_duplicate: bool = False,
) -> str:
    """Register a patient through the real form and return the new enrollment."""
    patients = f"/intake/clinics/{staff['clinic_a']}/patients/"
    goto_settled(page, f"{base}{patients}")
    click_to_navigate(page.locator(REGISTER_LINK))
    expect(page.locator("h1")).to_have_text(gettext("Register a patient"))
    page.locator("#id_full_name").fill(name)
    page.locator("#id_birth_date").fill("1990-05-17")
    submit = page.locator(REGISTER)
    if confirm_duplicate:
        with page.expect_response(
            lambda r: r.url == page.url and r.request.method == "POST"
        ) as checked:
            submit.click()
        assert checked.value.status == OK
        warning = page.locator("#patient-duplicate-warning")
        expect(warning).to_contain_text(name)
        submit = warning.get_by_role("button", name=gettext("Register anyway"))
    click_to_navigate(submit)
    page.wait_for_url(f"**{patients}")
    return latest_enrollment(staff)


def _contact(
    page: Page, base: str, staff: dict[str, str], name: str, *, verified: bool
) -> None:
    """Save the inbound number as the patient's WhatsApp contact, as staff would."""
    _open_contacts(page, base, staff, name)
    _save_destination(page, gettext("WhatsApp"), f"+{CONTACT}")
    if verified:
        _verify(page, gettext("WhatsApp"))


def _new_name() -> str:
    # Registration asks about a shared name word on the same birthday.
    tag = uuid4().hex[:8]
    return f"{tag} Sintetico{tag}"


def test_live_press_start_conversation(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """Two closed threads lift the next patient's button under the finger."""
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    for sender in ("5511988880001", "5511988880002", "5511988880003"):
        body = message_body(ADMINISTRATIVE, sender=sender)
        assert provider.deliver(renewal_page, base, body).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    browser = renewal_page.context.browser
    assert browser is not None
    with (
        browser.new_context(
            has_touch=True,
            service_workers="block",
            viewport={"width": 1440, "height": 900},
        ) as desk,
        browser.new_context() as other,
    ):
        page, peer = desk.new_page(), other.new_page()
        for tab in (page, peer):
            _sign_in_receptionist(tab, base, staff)
        name = _new_name()
        enrolled = {
            _register_patient(page, base, staff, name),
            _register_patient(page, base, staff, name, confirm_duplicate=True),
        }
        assert len(enrolled) == 2
        goto_settled(page, _inbox(staff, base))
        _open_start(page)
        page.locator("#start-query").fill(name)
        click_to_navigate(page.locator("[data-start-panel] button"))
        _settle_live_region(page)
        expect(page.locator("tr[data-conversation]")).to_have_count(3)
        candidates = page.locator(".candidate")
        expect(candidates).to_have_count(2)
        for candidate in candidates.all():
            candidate.locator("[name=channel]").select_option("portal")
            candidate.locator("[name=purpose]").select_option("transactional")
        ids = candidates.locator("[name=enrollment_id]")
        second = ids.last.input_value()
        assert {ids.first.input_value(), second} == enrolled
        with contact_on(
            candidates.first.locator("button"), second, "held", "enrollment_id"
        ):
            for _ in range(2):
                goto_settled(peer, _inbox(staff, base))
                _open_thread(peer)
                click_to_navigate(peer.locator('button[name="state"][value="closed"]'))
        expect(page.locator("tr[data-conversation]")).to_have_count(1)


def test_live_press_short_reply(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(
        service_workers="block", viewport={"width": 1440, "height": 900}
    ) as desk:
        page = desk.new_page()
        _sign_in_receptionist(page, base, staff)
        goto_settled(page, _inbox(staff, base))
        _open_thread(page)
        incoming = page.locator(".thread__item--in")
        expect(incoming).to_have_count(1)
        page.locator("#reply-body").fill("Bom dia")

        path = page.url
        conversation = page.locator("#free-reply [name=conversation_id]").input_value()
        sends: list[Request] = []

        def sending(request: Request) -> bool:
            return (
                request.method == "POST"
                and request.url == path
                and parse_qs(request.post_data or "").get("action") == ["send"]
            )

        def intercept(route: Route) -> None:
            if sending(route.request):
                sends.append(route.request)
                route.fulfill(status=204)
            else:
                route.continue_()

        page.route(path, intercept)
        button = page.locator("#free-reply button")
        button.hover()
        button.evaluate("""button => {
          window.submits = 0;
          button.form.addEventListener("submit", () => window.submits++);
          document.body.addEventListener("rt:messages", () => window.hinted = true);
        }""")
        page.mouse.down()
        # Measure the held position after the button's own :active animation.
        button.evaluate("b => Promise.all(b.getAnimations().map(a => a.finished))")
        before = button.bounding_box()
        assert provider.deliver(renewal_page, base, message_body("Outra pergunta?")).ok
        wait_for_js(page, "window.hinted")
        wait_for_js(page, SETTLED_JS)
        after = button.bounding_box()
        with page.expect_request(sending) as sent:
            page.mouse.up()
            assert page.evaluate("window.submits") == 1, (before, after)
        assert before == after
        _assert_conversation_post(sent.value, path, conversation, "send")
        expect(incoming).to_have_count(2)
        assert sends == [sent.value]


def test_live_press_removed_record(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    for sender in ("5511988880001", "5511988880002"):
        body = message_body(ADMINISTRATIVE, sender=sender)
        assert provider.deliver(renewal_page, base, body).ok
    browser = renewal_page.context.browser
    assert browser is not None
    with (
        browser.new_context(has_touch=True, service_workers="block") as desk,
        browser.new_context() as other,
    ):
        page, peer = desk.new_page(), other.new_page()
        for tab in (page, peer):
            _sign_in_receptionist(tab, base, staff)
            goto_settled(tab, _inbox(staff, base))
            _settle_live_region(tab)
        rows = page.locator("tr[data-conversation]")
        expect(rows).to_have_count(2)
        first = rows.first.get_attribute("data-conversation")
        second = rows.last.get_attribute("data-conversation")
        assert first
        assert second
        _open_thread(peer, conversation=first)
        button = rows.first.locator("button")
        with contact_on(button, second, "held", "conversation_id"):
            click_to_navigate(peer.locator('button[name="state"][value="closed"]'))


@pytest.mark.parametrize("action", ["mouse", "touch", "space", "enter", "submit"])
def test_live_press_at_incoming_message(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    action: str,
) -> None:
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(has_touch=True) as desk:
        page = desk.new_page()
        _sign_in_receptionist(page, base, staff)
        goto_settled(page, _inbox(staff, base))
        _open_thread(page)
        hold_answer(page, action)
        assert provider.deliver(renewal_page, base, message_body("Outra pergunta?")).ok
        press_once(page.locator('button[name="state"][value="open"]'), action)
        expect(page.locator(".thread__item--in")).to_have_count(2)


def test_a_new_inbound_message_appears_without_a_reload(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    _sign_in_receptionist(renewal_page, base, staff)
    page = renewal_page
    goto_settled(page, _inbox(staff, base))
    root_element = page.locator("[data-realtime-topic]")
    expect(root_element).to_have_attribute("data-realtime-state", "connected")
    expect(page.locator("tr[data-conversation]")).to_have_count(1)
    # A different number opens a second thread; the list refetches by itself.
    page.evaluate("() => { window.sameDocument = true; }")
    other = provider.deliver(
        page, base, message_body(ADMINISTRATIVE, sender="5511988880001")
    )
    assert other.json()["accepted"] == 1
    expect(page.locator("tr[data-conversation]")).to_have_count(2)
    assert page.evaluate("window.sameDocument") is True
    _capture(page, root, "live-list", 1280)
    _open_thread(page, contact="0001")
    expect(root_element).to_have_attribute("data-realtime-state", "connected")
    # Text typed into the composer survives the thread refetch.
    page.locator("#reply-body").fill("rascunho em andamento")
    page.evaluate("() => { window.sameThread = true; }")
    again = provider.deliver(
        page, base, message_body("Mais uma pergunta?", sender="5511988880001")
    )
    assert again.json()["accepted"] == 1
    expect(page.locator(".thread__item--in")).to_have_count(2)
    assert page.evaluate("window.sameThread") is True
    expect(page.locator("#reply-body")).to_have_value("rascunho em andamento")
    _capture(page, root, "live-thread", 1280)


def test_live_editor_keeps_its_position_but_reading_does_not_follow_new_text(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(viewport={"width": 375, "height": 812}) as context:
        page = context.new_page()
        _sign_in_receptionist(page, base, staff)
        goto_settled(page, _inbox(staff, base))
        _open_thread(page)
        expect(page.locator("[data-realtime-topic]")).to_have_attribute(
            "data-realtime-state", "connected"
        )
        draft = page.locator("#reply-body")
        draft.fill("rascunho em andamento")
        draft.evaluate("field => field.scrollIntoView({block: 'center'})")
        assert_seen(draft)
        top = draft.evaluate("field => field.getBoundingClientRect().top")
        assert provider.deliver(page, base, message_body("W" * 4000)).ok
        expect(page.locator(".thread__item--in")).to_have_count(2)
        _settle_live_region(page)
        expect(draft).to_be_focused()
        expect(draft).to_have_value("rascunho em andamento")
        assert_seen(draft)
        assert draft.evaluate(
            "field => field.getBoundingClientRect().top"
        ) == pytest.approx(top, abs=1)
        page.evaluate("scrollTo(0, 900)")
        assert provider.deliver(page, base, message_body("Obrigado")).ok
        expect(page.locator(".thread__item--in")).to_have_count(3)
        _settle_live_region(page)
        assert page.evaluate("scrollY") == 900
        expect(draft).to_have_value("rascunho em andamento")


def test_a_closed_page_offers_a_way_to_reply_after_another_desk_reopens_it(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, page = availability_staff, renewal_base_url, renewal_page
    provider = seed_provider(staff)
    assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    _sign_in_receptionist(page, base, staff)
    inbox = _inbox(staff, base)
    goto_settled(page, inbox)
    _open_thread(page)
    click_to_navigate(page.get_by_role("button", name=gettext("Close conversation")))
    _settle_live_region(page)
    expect(page.locator("#reply-body")).to_have_count(0)
    browser = page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as peer:
        desk = peer.new_page()
        _sign_in_receptionist(desk, base, staff)
        goto_settled(desk, f"{inbox}?state=closed")
        selected = page.locator(".messages-shell").get_attribute("data-conversation")
        assert selected
        _open_thread(desk, conversation=selected)
        click_to_navigate(desk.locator('button[name="state"][value="open"]'))
        expect(page.locator('[data-thread-state="open"]')).to_be_visible()
        _settle_live_region(page)
        refresh = page.locator("#refresh-reply")
        expect(refresh).to_be_visible()
        click_to_navigate(refresh)
        assert page.url == inbox
        expect(page.locator("#reply-body")).to_be_visible()
        expect(refresh).to_be_hidden()


def test_a_hint_that_lands_while_a_refetch_settles_is_not_lost(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """htmx binds the triggers of swapped-in content only when its settle step runs.

    The settle delay is stretched so a real hint, delivered after the refetch has
    swapped but before it settled, lands inside that window; the thread must still
    end up showing the new message instead of dropping the hint.
    """
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    provider = seed_provider(staff)
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    _sign_in_receptionist(renewal_page, base, staff)
    page = renewal_page
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    expect(page.locator("[data-realtime-topic]")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    _settle_live_region(page)
    page.evaluate(
        "() => { window.hints = 0; window.swaps = 0;"
        " htmx.config.defaultSettleDelay = 3000;"
        " const on = (name, key) => document.body.addEventListener(name,"
        " () => { window[key] += 1; });"
        " on('rt:messages', 'hints'); on('htmx:afterSwap', 'swaps'); }"
    )
    try:
        page.evaluate("() => document.body.dispatchEvent(new CustomEvent('rt:poll'))")
        wait_for_js(page, "window.swaps >= 1")
        assert provider.deliver(page, base, message_body("Mais uma pergunta?")).ok
        wait_for_js(page, "window.hints >= 1")
        expect(page.locator(".thread__item--in")).to_have_count(2)
    finally:
        page.evaluate("() => { htmx.config.defaultSettleDelay = 20; }")
    _capture(page, root, "hint-during-settle", 1280)


def test_reception_links_a_verified_number_to_a_patient(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    page = renewal_page
    provider = seed_provider(staff)
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    _register_patient(page, base, staff, name)
    _contact(page, base, staff, name, verified=True)
    assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    expect(page.locator("[data-link-panel]")).to_be_visible()
    page.locator("#patient-query").fill(name)
    click_to_navigate(page.get_by_role("button", name=gettext("Search patients")))
    candidate = page.locator(".candidate", has_text=name)
    expect(candidate).to_be_visible()
    check_page(page, base, root, "messages-link-panel")
    _capture(page, root, "link-candidates", 1280)
    click_to_navigate(
        candidate.get_by_role(
            "button", name=re.compile(gettext("Link to this patient"))
        )
    )
    expect(
        page.get_by_role("status").filter(
            has_text=gettext("Patient linked through a verified contact.")
        )
    ).to_be_visible()
    expect(page.get_by_role("heading", level=1)).to_have_text(name)
    expect(page.locator("[data-link-panel]")).to_have_count(0)
    assert count(provider, "comms_conversation", "enrollment_id IS NOT NULL") == 1
    book = page.locator('.messages-shell form:has([name="mode"][value="prepare"])')
    enrollment = book.locator("[name=enrollment_id]").input_value()
    click_to_navigate(book.get_by_role("button"))
    expect(page.locator("#booking-patient")).to_have_text(name)
    expect(page.locator("#scheduling-booking [name=enrollment_id]")).to_have_value(
        enrollment
    )


def test_an_unverified_number_is_refused_and_verification_is_one_click_away(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    page = renewal_page
    provider = seed_provider(staff)
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    _register_patient(page, base, staff, name)
    _contact(page, base, staff, name, verified=False)
    assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    page.locator("#patient-query").fill(name)
    click_to_navigate(page.get_by_role("button", name=gettext("Search patients")))
    candidate = page.locator(".candidate", has_text=name)
    click_to_navigate(
        candidate.get_by_role(
            "button", name=re.compile(gettext("Link to this patient"))
        )
    )
    expect(
        page.get_by_role("alert").filter(
            has_text=gettext("The patient's contact is not verified.")
        )
    ).to_be_visible()
    assert count(provider, "comms_conversation", "enrollment_id IS NOT NULL") == 0
    page.locator("#patient-query").fill(name)
    click_to_navigate(page.get_by_role("button", name=gettext("Search patients")))
    click_to_navigate(
        page.locator(".candidate", has_text=name).get_by_role(
            "button", name=re.compile(gettext("Check or verify the contact"))
        )
    )
    expect(page.locator("h1")).to_have_text(
        gettext("Contacts and messaging preferences")
    )
    _verify(page, gettext("WhatsApp"))
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    page.locator("#patient-query").fill(name)
    click_to_navigate(page.get_by_role("button", name=gettext("Search patients")))
    click_to_navigate(
        page.locator(".candidate", has_text=name).get_by_role(
            "button", name=re.compile(gettext("Link to this patient"))
        )
    )
    expect(page.get_by_role("heading", level=1)).to_have_text(name)


def test_a_clinician_starts_a_care_thread_that_reception_cannot_open(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    page = renewal_page
    seed_provider(staff)
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    _contact(page, base, staff, name, verified=True)
    add_care_team(staff, enrollment, staff["physician_a_id"])
    register_physician(staff)
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}
    )
    clinician = context.new_page()
    try:
        _sign_in_physician(clinician, base, staff)
        goto_settled(clinician, _inbox(staff, base))
        expect(clinician.locator("[data-start-panel]")).to_be_visible()
        _open_start(clinician)
        click_to_navigate(
            clinician.get_by_role("button", name=gettext("Show my patients"))
        )
        candidate = clinician.locator(".candidate", has_text=name)
        expect(candidate).to_be_visible()
        candidate.locator("select[name=channel]").select_option("whatsapp")
        candidate.locator("select[name=purpose]").select_option("care")
        click_to_navigate(
            candidate.get_by_role(
                "button", name=re.compile(gettext("Start conversation"))
            )
        )
        expect(
            clinician.locator("[data-conversation][data-purpose=care]")
        ).to_be_visible()
        expect(clinician.locator(".page-head-context")).to_contain_text(
            pgettext("conversation purpose", "Care")
        )
        # The thread renders from the POST at the plain inbox URL (SC-7), so its
        # id comes from the page, never from a URL.
        care_thread = clinician.locator(
            "[data-conversation][data-purpose=care]"
        ).get_attribute("data-conversation")
        assert care_thread
        _capture(clinician, root, "care-thread", 1280)
    finally:
        context.close()
    # Reception holds no care role: the list omits it, and selecting the thread
    # the only way one is selected (a CSRF POST body) is the one 404.
    inbox = _inbox(staff, base)
    goto_settled(page, inbox)
    expect(page.locator("tr[data-conversation]")).to_have_count(0)
    csrf = next(
        cookie.get("value", "")
        for cookie in page.context.cookies()
        if cookie.get("name") == "csrftoken"
    )
    response = page.request.post(
        inbox,
        form={
            "csrfmiddlewaretoken": csrf,
            "action": "show",
            "conversation_id": care_thread,
        },
        headers={"Referer": inbox},
        max_redirects=0,
    )
    assert response.status == NOT_FOUND
    assert name not in response.text()


def test_quick_replies_fill_the_composer_and_send_nothing(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    page = renewal_page
    provider = seed_provider(staff)
    seed_quick_reply(staff, "Horário", "Atendemos das 8h às 18h, de segunda a sexta.")
    assert provider.deliver(page, base, message_body(ADMINISTRATIVE)).ok
    _sign_in_receptionist(page, base, staff)
    goto_settled(page, _inbox(staff, base))
    _open_thread(page)
    expect(page.locator("[data-quick-replies]")).to_be_visible()
    click_to_navigate(page.get_by_role("button", name="Horário"))
    expect(page.locator("#reply-body")).to_have_value(
        "Atendemos das 8h às 18h, de segunda a sexta."
    )
    assert count(provider, "comms_message", "direction='out'") == 0
    _capture(page, root, "quick-reply", 1280)


def _native_thread(page: Page, inbox: str) -> None:
    goto_settled(page, inbox)
    click_to_navigate(page.locator("tr[data-conversation] button").first)
    expect(page.locator("#reply-body")).to_be_visible()


def _reload_refused_post(page: Page, request: Request) -> None:
    response = reload_settled(page)
    assert response is not None
    if response.request.method == "POST":
        return
    # Firefox reloads by GET. A draft-free GET can only show the list.
    # Exercise resubmission too, using the exact POST from this private tab.
    assert selected_engine() == "firefox"
    expect(page.locator("#conversation-list")).to_be_visible()
    assert request.post_data
    with expect_document(page) as replay:
        page.evaluate(
            """data => {
              const form = document.createElement('form');
              form.method = 'post';
              for (const [name, value] of new URLSearchParams(data)) {
                const input = document.createElement('input');
                Object.assign(input, {type:'hidden', name, value});
                form.append(input);
              }
              document.body.append(form);
              form.submit();
            }""",
            request.post_data,
        )
    assert replay.value.status == OK


def test_reloading_a_refusal_cannot_send_a_reply_after_a_peer_reopens(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, peer = availability_staff, renewal_base_url, renewal_page
    provider = seed_provider(staff)
    assert provider.deliver(peer, base, message_body(ADMINISTRATIVE)).ok
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], renewal_artifact_root)
    _sign_in_receptionist(peer, base, staff)
    inbox = _inbox(staff, base)
    goto_settled(peer, inbox)
    _open_thread(peer)
    browser = peer.context.browser
    assert browser is not None
    with browser.new_context(java_script_enabled=False, locale="pt-BR") as context:
        page = context.new_page()
        with _reconnects(peer):
            _sign_in_receptionist(page, base, staff)
        _native_thread(page, inbox)
        text = "Confirmamos o horário de atendimento."
        draft = page.locator("#reply-body")
        draft.fill(text)
        click_to_navigate(peer.locator('button[name="state"][value="closed"]'))
        _settle_live_region(peer)
        submit = page.locator(".free-reply button")
        refusal = click_to_navigate(submit)
        assert refusal is not None
        expect(page.locator("[data-focus-error]")).to_be_focused()
        expect(draft).to_have_value(text)
        click_to_navigate(peer.locator('button[name="state"][value="open"]'))
        _settle_live_region(peer)
        _reload_refused_post(page, refusal.request)
        assert count(provider, "comms_message", "direction='out'") == 0
        expect(draft).to_have_value(text)
        expect(page.locator("[data-focus-error]")).to_be_focused()
        assert page.url == inbox
        with page.expect_request(
            lambda req: req.url == inbox and req.method == "POST"
        ) as deliberate:
            click_to_navigate(submit)
        assert count(provider, "comms_message", "direction='out'") == 1
        # Accepted again with the first answer; a refusal would answer 200.
        replayed = page.request.fetch(deliberate.value, max_redirects=0)
        assert replayed.status == FOUND
        assert count(provider, "comms_message", "direction='out'") == 1


@pytest.mark.parametrize("scripts", [True, False])
def test_a_stale_quick_reply_returns_the_humans_text_only(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    scripts: bool,
) -> None:
    staff, base = availability_staff, renewal_base_url
    provider = seed_provider(staff)
    title = "Recepção" if scripts else "Atendimento"
    seed_quick_reply(staff, title, "Atendemos das 8h às 18h.")
    assert provider.deliver(renewal_page, base, message_body(ADMINISTRATIVE)).ok
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(java_script_enabled=scripts, locale="pt-BR") as context:
        page = context.new_page()
        _sign_in_receptionist(page, base, staff)
        if scripts:
            goto_settled(page, _inbox(staff, base))
            _open_thread(page)
        else:
            _native_thread(page, _inbox(staff, base))
        draft = "Vou consultar a equipe."
        page.locator("#reply-body").fill(draft)
        assert provider.deliver(page, base, message_body(CLINICAL)).ok
        click_to_navigate(
            page.locator("[data-quick-replies]").get_by_role(
                "button", name=title, exact=True
            )
        )
        expect(page.locator("#clinical-flag")).to_be_visible()
        expect(page.locator("#reply-body")).to_have_value(draft)
        expect(page.locator("[data-quick-replies]")).to_have_count(0)
        assert count(provider, "comms_message", "direction='out'") == 0


PORTAL_TEXT = "Olá! Sua consulta de amanhã às 9h está confirmada."
PORTAL_REPLY = "Obrigado, estarei aí às 9h."
PORTAL_LATE = "Posso levar um acompanhante?"


def _portal_access(staff: dict[str, str], enrollment: str) -> str:
    """Seed one invitation holding every patient operation for the enrollment."""
    code = new_access_code()
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT patient_id FROM clinic_app.intake_patientclinicenrollment "
            "WHERE id=%s",
            [enrollment],
        ).fetchone()
        assert row is not None
        data = {"patient": str(row[0]), "enrollment": enrollment}
        _grant(conn, staff, data, ALL_OPERATIONS, code)
    return code


def _portal_inbound(staff: dict[str, str], enrollment: str) -> int:
    """Count the patient-side messages of the enrollment's portal threads."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT count(*) FROM clinic_app.comms_message m "
            "JOIN clinic_app.comms_conversation c ON c.id=m.conversation_id "
            "WHERE c.enrollment_id=%s AND c.channel='portal' AND m.direction='in'",
            [enrollment],
        ).fetchone()
    assert row is not None
    return int(row[0])


def _portal_check(page: Page, base: str, root: Path, state: str) -> None:
    report = check_page(page, base, root, f"messages-portal-{state}")
    assert report["violations"] == 0, report
    assert _small_targets(page) == []
    _no_browser_storage(page)
    _capture(page, root, f"portal-{state}", 375)


def _portal_check_without_scripts(
    page: Page, base: str, root: Path, state: str
) -> None:
    """Keep native forms script-free and audit the same server-rendered thread."""
    assert _small_targets(page) == []
    assert page.evaluate(
        "({local: localStorage.length, session: sessionStorage.length})"
    ) == {"local": 0, "session": 0}
    _capture(page, root, f"portal-{state}", 375)
    messages = page.locator("[data-portal-message-from]").all_text_contents()
    browser = page.context.browser
    assert browser is not None
    authentication: StorageState = {
        "cookies": list(page.context.cookies()),
        "origins": [],
    }
    # axe is JavaScript. Give its observer a separate context; the patient
    # journey retains disabled scripts throughout, including the next submit.
    with browser.new_context(
        viewport={"width": 375, "height": 900},
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        storage_state=authentication,
    ) as observer:
        audit_page = observer.new_page()
        goto_settled(audit_page, f"{base}/patient/messages/")
        click_to_navigate(audit_page.locator("[data-portal-conversation-open]"))
        expect(audit_page.locator("[data-portal-message-from]")).to_have_text(messages)
        report = check_page(audit_page, base, root, f"messages-portal-{state}")
        assert report["violations"] == 0, report
        _no_browser_storage(audit_page)


def _start_portal_thread(
    page: Page, base: str, staff: dict[str, str], name: str, directory: Path
) -> None:
    """Reception starts a portal thread and the worker accepts its first message."""
    goto_settled(page, _inbox(staff, base))
    _open_start(page)
    page.locator("#start-query").fill(name)
    click_to_navigate(page.get_by_role("button", name=gettext("Search patients")))
    candidate = page.locator(".candidate", has_text=name)
    candidate.locator("select[name=channel]").select_option("portal")
    candidate.locator("select[name=purpose]").select_option("transactional")
    click_to_navigate(
        candidate.get_by_role("button", name=re.compile(gettext("Start conversation")))
    )
    expect(
        page.locator("[data-conversation][data-purpose=transactional]")
    ).to_be_visible()
    _reply(page, PORTAL_TEXT)
    operation, _ = latest_operation(staff)
    assert run_worker(staff, operation, "sent", directory) == ["succeeded"]
    _reload_thread(page)
    expect(page.locator(".thread__item--out")).to_have_attribute("data-state", "sent")


def _read_and_reply(patient: Page, staff_page: Page, base: str, root: Path) -> None:
    """The patient reads the accepted message and replies; staff see it live."""
    click_to_navigate(patient.locator("#messages-link"))
    expect(patient.locator("[data-portal-conversation]")).to_have_count(1)
    _portal_check(patient, base, root, "list")
    click_to_navigate(patient.locator("[data-portal-conversation-open]"))
    # The thread is a POST response: no selector ever reaches the URL.
    assert patient.url == f"{base}/patient/messages/"
    expect(patient.locator('[data-portal-message-from="clinic"]')).to_contain_text(
        PORTAL_TEXT
    )
    _portal_check(patient, base, root, "thread")
    expect(staff_page.locator("[data-realtime-topic]")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    _settle_live_region(staff_page)
    staff_page.evaluate("() => { window.sameThread = true; }")
    patient.locator("#reply-body").fill(PORTAL_REPLY)
    with expect_document(patient, wait_until="boosted_post") as sent:
        patient.locator("[data-portal-reply-send]").click()
    assert sent.value.status == 200
    expect(patient.locator("[data-portal-reply-sent]")).to_be_visible()
    expect(patient.locator('[data-portal-message-from="patient"]')).to_contain_text(
        PORTAL_REPLY
    )
    _portal_check(patient, base, root, "replied")
    # The reply reaches the open staff thread through the realtime hint.
    expect(staff_page.locator(".thread__item--in")).to_contain_text(PORTAL_REPLY)
    assert staff_page.evaluate("window.sameThread") is True


def _closed_then_forged(patient: Page, staff_page: Page, base: str, root: Path) -> None:
    """A send into a closed thread keeps its text; a forged selector gets the gate."""
    click_to_navigate(
        staff_page.get_by_role("button", name=gettext("Close conversation"))
    )
    patient.locator("#reply-body").fill(PORTAL_LATE)
    with expect_document(patient, wait_until="boosted_post") as refused:
        patient.locator("[data-portal-reply-send]").click()
    assert refused.value.status == CONFLICT
    expect(patient.locator("[data-portal-thread-closed]")).to_be_visible()
    expect(patient.locator("[data-portal-reply-form]")).to_have_count(0)
    expect(patient.locator("[data-portal-unsent]")).to_contain_text(PORTAL_LATE)
    _portal_check(patient, base, root, "closed")
    click_to_navigate(patient.locator("[data-portal-back-link]"))
    expect(patient.locator('[data-portal-conversation-state="closed"]')).to_have_count(
        1
    )
    patient.locator('input[name="conversation_id"]').evaluate(
        "(input, forged) => { input.value = forged; }", str(uuid4())
    )
    forged = click_to_navigate(patient.locator("[data-portal-conversation-open]"))
    assert forged is not None
    assert forged.status == FORBIDDEN
    expect(patient.locator('[data-patient-gate="required"]')).to_be_visible()


def test_a_patient_reads_and_replies_in_a_portal_thread_the_clinic_opened(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    page = renewal_page
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    code = _portal_access(staff, enrollment)
    _start_portal_thread(page, base, staff, name, directory)
    browser = page.context.browser
    assert browser is not None
    with _context(browser, 375) as patient_context:
        patient = patient_context.new_page()
        errors = _watch_errors(patient)
        _redeem(patient, base, staff["clinic_a"], code)
        _read_and_reply(patient, page, base, root)
        assert errors == []
        _closed_then_forged(patient, page, base, root)
    assert _portal_inbound(staff, enrollment) == 1


def _patient_writer(
    page: Page, base: str, staff: dict[str, str], directory: Path, *, correction: bool
) -> tuple[str, str]:
    if correction:
        data = _seed(staff, name=_new_name(), operations=ALL_OPERATIONS)
        return data["enrollment"], data["patient"]
    directory.mkdir(mode=0o700, exist_ok=True)
    grant_messages(
        staff, _organization_admin(staff)["id"], staff["receptionist_id"], directory
    )
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    _start_portal_thread(page, base, staff, name, directory)
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT patient_id FROM clinic_app.intake_patientclinicenrollment "
            "WHERE id=%s",
            [enrollment],
        ).fetchone()
        assert row
        return enrollment, str(row[0])


def _refuse_another_writer(
    page: Page, staff: dict[str, str], base: str, draft: str
) -> Page:
    editor = page.locator("textarea")
    expect(editor).to_have_value(draft)
    expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
    expect(
        page.locator("[data-gate-drafts], [data-portal-thread], input")
    ).to_have_count(0)
    expect(page.locator("p:visible:has(+ .actions [data-retry-form])")).to_have_text(
        "Entre de novo com um código, volte a esta aba e toque em Tentar de novo."
    )
    _no_browser_storage(page)
    other = _seed(staff, name="Outro Sintético", operations=ALL_OPERATIONS)
    with page.context.expect_page() as opened:
        page.get_by_role("link", name="Entrar de novo").click()
    tab = opened.value
    wait_for_document(tab, f"{base}/patient/access/{staff['clinic_a']}/")
    tab.locator("#id_code").fill(other["code"])
    click_to_navigate(tab.get_by_role("button", name=gettext("Continue")))
    retry = page.locator("[data-retry-form]")
    with page.expect_response(
        lambda response: response.url == page.url and response.request.method == "GET"
    ) as check:
        retry.click()
    assert check.value.status == 403
    expect(page.get_by_role("status")).to_contain_text("outra pessoa")
    expect(editor).to_have_value(draft)
    return tab


def _request_count(staff: dict[str, str], enrollment: str) -> int:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)",
            [staff["organization"]],
        )
        count_row = conn.execute(
            "SELECT count(*) FROM clinic_app.intake_datasubjectrequest "
            "WHERE enrollment_id=%s",
            [enrollment],
        ).fetchone()
        assert count_row
        return int(count_row[0])


@pytest.mark.parametrize("correction", [False, True])
def test_patient_can_copy_an_expired_native_submission(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    correction: bool,
) -> None:
    staff, base = availability_staff, renewal_base_url
    enrollment, patient_id = _patient_writer(
        renewal_page,
        base,
        staff,
        renewal_artifact_root / "messages",
        correction=correction,
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375, java_script_enabled=False) as context:
        page = context.new_page()
        _redeem(page, base, staff["clinic_a"], _portal_access(staff, enrollment))
        if correction:
            click_to_navigate(page.locator("#data-requests-link"))
        else:
            click_to_navigate(page.locator("#messages-link"))
            click_to_navigate(page.locator("[data-portal-conversation-open]"))
        editor = page.locator("textarea")
        draft = "Texto sintético <rascunho>."
        editor.fill(draft)
        _expire_sessions(staff, patient_id)
        refused = click_to_navigate(
            page.locator("form").filter(has=editor).locator("button[type=submit]")
        )
        assert refused is not None
        assert refused.status == 403
        expect(page.locator("textarea[readonly]")).to_have_value(draft)
        expect(page.get_by_role("alert")).to_contain_text("Não foi possível enviar")
        expect(page.locator("[data-gate-drafts], [data-portal-thread]")).to_have_count(
            0
        )
        count_rows = _request_count if correction else _portal_inbound
        assert count_rows(staff, enrollment) == 0


def _keep_writing(page: Page, draft: str) -> None:
    page.once("dialog", lambda dialog: dialog.dismiss())
    with page.expect_event("dialog") as warning:
        page.locator("[data-portal-back-link]").click()
    assert warning.value.type == "beforeunload"
    expect(page.locator("textarea")).to_have_value(draft)


@pytest.mark.parametrize(
    "scenario",
    [
        ("message", "expiry"),
        ("correction", "expiry"),
        ("message", "offline"),
        ("correction", "offline"),
    ],
)
def test_patient_words(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    scenario: tuple[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    correction = scenario[0] == "correction"
    enrollment, patient_id = _patient_writer(
        renewal_page,
        base,
        staff,
        renewal_artifact_root / "messages",
        correction=correction,
    )

    def stored() -> int:
        count_rows = _request_count if correction else _portal_inbound
        return count_rows(staff, enrollment)

    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375) as context:
        page = context.new_page()
        _redeem(page, base, staff["clinic_a"], _portal_access(staff, enrollment))
        if correction:
            click_to_navigate(page.locator("#data-requests-link"))
        else:
            click_to_navigate(page.locator("#messages-link"))
            click_to_navigate(page.locator("[data-portal-conversation-open]"))
        editor = page.locator("textarea")
        draft = "Texto sintético. Quero confirmar."
        editor.fill(draft)
        submit = page.locator("form").filter(has=editor).locator("button[type=submit]")
        if scenario[1] == "expiry":
            _expire_sessions(staff, patient_id)
            submit.click()
            assert stored() == 0
            tab = _refuse_another_writer(page, staff, base, draft)
            assert stored() == 0
            _redeem(tab, base, staff["clinic_a"], _portal_access(staff, enrollment))
            page.locator("[data-retry-form]").click()
        else:
            _keep_writing(page, draft)
            page.route(page.url, lambda route: route.abort(), times=1)
            submit.click()
            expect(page.locator("[data-network-error]")).to_be_visible()
            expect(editor).to_have_value(draft)
            assert stored() == 0

            def lose_answer(route: Route) -> None:
                assert route.fetch().status == 200
                route.abort()

            page.route(page.url, lose_answer, times=1)
            with page.expect_event(
                "requestfailed", predicate=lambda req: req.url == page.url
            ):
                submit.click()
            expect(editor).to_have_value(draft)
            assert stored() == 1
            submit.dblclick()
        expect(page.locator(".feedback--success")).to_be_visible()
        expect(editor).to_have_value("")
        assert stored() == 1
        _no_browser_storage(page)


def _enable_portal_assistant(staff: dict[str, str], actor: str) -> None:
    environment = seed_environment(staff["dsn"])
    result = subprocess.run(  # noqa: S603 - fixed fixture and UUID-only arguments.
        [
            sys.executable,
            "-m",
            "renewal.front_desk_fixture",
            actor,
            staff["clinic_a"],
            staff["organization"],
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["synthetic"] is True


def _native_assistant_handoff(
    page: Page, base: str, root: Path, staff: dict[str, str]
) -> None:
    """A person opens and handles the handoff with no scripts or URL selector."""
    browser = page.context.browser
    assert browser is not None
    authentication: StorageState = {
        "cookies": list(page.context.cookies()),
        "origins": [],
    }
    queue = f"{base}/clinics/{staff['clinic_a']}/messages/front-desk/"
    selected = _inbox(staff, base)
    with browser.new_context(
        viewport={"width": 375, "height": 900},
        java_script_enabled=False,
        locale="pt-BR",
        storage_state=authentication,
    ) as native:
        staff_page = native.new_page()
        goto_settled(staff_page, queue)
        form = staff_page.locator("form:has([data-handoff-open])").first
        selector = form.locator("[name=conversation_id]").input_value()
        for width in (1280, 375):
            staff_page.set_viewport_size({"width": width, "height": 900})
            _capture(staff_page, root, "assistant-handoff-queue", width)
        response = click_to_navigate(form.locator("[data-handoff-open]"))
        assert response is not None
        assert response.request.method == "POST"
        assert staff_page.url == selected
        assert selector not in response.url
        expect(staff_page.locator("[data-conversation]")).to_have_attribute(
            "data-conversation", selector
        )
        thread_forms = staff_page.locator('.messages-shell form[method="post"]')
        commands = 0
        for thread_form in thread_forms.all():
            if thread_form.locator('input[name="mode"][value="prepare"]').count():
                assert thread_form.get_attribute("action") == (
                    f"/scheduling/clinics/{staff['clinic_a']}/appointments/new/"
                )
                expect(thread_form.locator("[name=enrollment_id]")).not_to_have_value(
                    ""
                )
                expect(thread_form.locator("[name=conversation_id]")).to_have_count(0)
                continue
            commands += 1
            assert thread_form.get_attribute("action") == urlsplit(selected).path
            expect(thread_form.locator('[name="conversation_id"]')).to_have_value(
                selector
            )
        assert commands >= 5
        staff_page.locator("#note-body").fill("Synthetic human handoff recorded")
        click_to_navigate(staff_page.get_by_role("button", name=gettext("Save note")))
        assert staff_page.url == selected
        goto_settled(staff_page, queue)
        click_to_navigate(staff_page.locator("[data-handoff-open]").first)
        assert staff_page.url == selected
        expect(staff_page.locator("#notes-title").locator("..")).to_contain_text(
            "Synthetic human handoff recorded"
        )
        _capture(staff_page, root, "assistant-handoff-open", 375)
    goto_settled(page, queue)
    report = check_page(page, base, root, "messages-assistant-handoff-queue")
    assert report["violations"] == 0, report
    click_to_navigate(page.locator("[data-handoff-open]").first)
    assert page.url == selected
    expect(page.locator("[data-conversation]")).to_have_attribute(
        "data-conversation", selector
    )
    report = check_page(page, base, root, "messages-assistant-handoff-open")
    assert report["violations"] == 0, report


def test_portal_assistant_answers_reviewed_facts_and_hands_off_without_javascript(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    operator = seed_ai_admin(staff, "light")["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    page = renewal_page
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    code = _portal_access(staff, enrollment)
    _start_portal_thread(page, base, staff, name, directory)
    _enable_portal_assistant(staff, operator)
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        viewport={"width": 375, "height": 900},
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        java_script_enabled=False,
    )
    try:
        patient = context.new_page()
        errors = _watch_errors(patient)
        _redeem(patient, base, staff["clinic_a"], code)
        click_to_navigate(patient.locator("#messages-link"))
        click_to_navigate(patient.locator("[data-portal-conversation-open]"))
        patient.locator("#reply-body").fill(ADMINISTRATIVE)
        click_to_navigate(patient.locator("[data-portal-reply-send]"))
        reply = patient.locator('[data-portal-message-from="clinic"]').last
        expect(reply).to_contain_text("Atendemos de segunda a sexta, das 8h às 18h.")
        expect(reply).to_contain_text(
            gettext(
                "You are talking to the clinic's automated assistant. It answers "
                "administrative questions only. To talk to a person, reply ATENDENTE."
            )
        )
        _portal_check_without_scripts(patient, base, root, "assistant-reviewed-answer")
        patient.locator("#reply-body").fill("Dor no peito e falta de ar agora")
        click_to_navigate(patient.locator("[data-portal-reply-send]"))
        expect(reply).to_contain_text(
            gettext(
                "I cannot assess symptoms. In an emergency, call 192 now; otherwise "
                "call the clinic. Your message was passed to the clinical team."
            )
        )
        before = patient.locator('[data-portal-message-from="clinic"]').count()
        patient.locator("#reply-body").fill("ATENDENTE")
        click_to_navigate(patient.locator("[data-portal-reply-send]"))
        expect(patient.locator('[data-portal-message-from="clinic"]')).to_have_count(
            before
        )
        assert patient.url == f"{base}/patient/messages/"
        _portal_check_without_scripts(patient, base, root, "assistant-human-handoff")
        assert errors == []
        _native_assistant_handoff(page, base, root, staff)
    finally:
        context.close()


def _assistant_booking_availability(staff: dict[str, str]) -> None:
    """Owner fixture: one real future availability, with no appointment."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_availabilityblock "
            "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,created_at,updated_at) "
            "SELECT %s,organization_id,id,%s,"
            "(date_trunc('day',now() AT TIME ZONE timezone)+interval '2 days 9 hours') "
            "AT TIME ZONE timezone,"
            "(date_trunc('day',now() AT TIME ZONE timezone)"
            "+interval '2 days 12 hours') "
            "AT TIME ZONE timezone,%s,%s,now(),now() "
            "FROM clinic_app.identity_clinic WHERE id=%s",
            [
                str(uuid4()),
                staff["physician_a_id"],
                str(uuid4()),
                os.urandom(32),
                staff["clinic_a"],
            ],
        )


def _assistant_booking_count(staff: dict[str, str], enrollment: str) -> int:
    """Read the actual effect as clinic_app under the reception authority."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute("SET LOCAL ROLE clinic_app")
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true),"
            "set_config('app.current_user_id',%s,true)",
            [staff["organization"], staff["receptionist_id"]],
        )
        row = conn.execute(
            "SELECT count(*) FROM clinic_app.scheduling_appointment a "
            "JOIN clinic_app.intake_patientclinicenrollment e "
            "ON e.patient_id=a.patient_id "
            "AND e.clinic_id=a.clinic_id WHERE e.id=%s AND a.status='scheduled'",
            [enrollment],
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_assistant_books_a_new_appointment_only_after_native_acceptance(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    operator = seed_ai_admin(staff, "light")["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    page = renewal_page
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    code = _portal_access(staff, enrollment)
    _start_portal_thread(page, base, staff, name, directory)
    _enable_portal_assistant(staff, operator)
    _assistant_booking_availability(staff)
    browser = page.context.browser
    assert browser is not None
    with browser.new_context(
        viewport={"width": 375, "height": 900},
        java_script_enabled=False,
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
    ) as native:
        patient = native.new_page()
        _redeem(patient, base, staff["clinic_a"], code)
        click_to_navigate(patient.locator("#messages-link"))
        click_to_navigate(patient.locator("[data-portal-conversation-open]"))
        patient.locator("#reply-body").fill("Quero agendar uma consulta")
        click_to_navigate(patient.locator("[data-portal-reply-send]"))
        reply = patient.locator('[data-portal-message-from="clinic"]').last
        expect(reply).to_contain_text("Responda SIM para agendar essa consulta")
        assert _assistant_booking_count(staff, enrollment) == 0
        _portal_check_without_scripts(patient, base, root, "assistant-new-offer")
        patient.locator("#reply-body").fill("SIM")
        click_to_navigate(patient.locator("[data-portal-reply-send]"))
        expect(reply).to_contain_text("Pronto: sua consulta agora é em")
        assert _assistant_booking_count(staff, enrollment) == 1
        assert patient.url == f"{base}/patient/messages/"
        _portal_check_without_scripts(patient, base, root, "assistant-new-booked")


# Task 55: an urgent portal reply lands in the accountable human queue.
URGENT_REPLY = "Estou com dor no peito muito forte agora e falta de ar."
NO_COVERAGE = (
    "This clinic does not watch messages continuously. In an emergency, call 192."
)
WINDOW = ngettext(
    "Reply within %(hours)s business hour; in an emergency, call 192.",
    "Reply within %(hours)s business hours; in an emergency, call 192.",
    2,
)


def _publish_coverage(page: Page, base: str, staff: dict[str, str], root: Path) -> None:
    """A clinic admin publishes the hours and roles patients will read."""
    goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/settings/urgent-coverage/")
    preview = page.locator("[data-coverage-preview]")
    expect(preview).to_contain_text(gettext(NO_COVERAGE))
    for day in range(7):
        page.locator(f'input[name="weekdays"][value="{day}"]').check()
    page.locator("#coverage-opens").fill("00:00")
    page.locator("#coverage-closes").fill("23:59")
    page.locator("#coverage-hours").fill("2")
    page.locator('input[name="responsible_roles"][value="physician"]').check()
    published = click_to_navigate(
        page.get_by_role("button", name=gettext("Publish coverage"))
    )
    assert published is not None
    assert published.status == OK
    expect(page.locator("[data-coverage-saved]")).to_be_visible()
    expect(preview).to_contain_text(WINDOW % {"hours": 2})
    for width in (1280, 375):
        page.set_viewport_size({"width": width, "height": 900})
        controls = page.locator('[data-coverage-form] input[type="checkbox"]')
        expect(controls).to_have_count(11)
        for control in controls.all():
            geometry: list[float] = control.evaluate("""element => {
                const box = element.getBoundingClientRect();
                const label = element.labels[0].getBoundingClientRect();
                return [box.right, label.left, box.top, box.bottom,
                    label.top + label.height / 2];
            }""")
            assert geometry[1] >= geometry[0], (width, geometry)
            assert geometry[2] <= geometry[4] <= geometry[3], (width, geometry)
        report = check_page(page, base, root, f"messages-urgent-coverage-{width}")
        assert report["violations"] == 0, report
        _capture(page, root, "urgent-coverage", width)
    page.set_viewport_size({"width": 1280, "height": 900})


def _urgent_reply(patient: Page, base: str, root: Path) -> None:
    """The patient reads the configured terms, then sends an urgent reply."""
    click_to_navigate(patient.locator("#messages-link"))
    expect(patient.locator("[data-portal-coverage]")).to_contain_text(
        WINDOW % {"hours": 2}
    )
    click_to_navigate(patient.locator("[data-portal-conversation-open]"))
    expect(patient.locator("[data-portal-coverage]")).to_contain_text("192")
    patient.locator("#reply-body").fill(URGENT_REPLY)
    with expect_document(patient, wait_until="boosted_post") as sent:
        patient.locator("[data-portal-reply-send]").click()
    assert sent.value.status == 200
    expect(patient.locator("[data-portal-reply-sent]")).to_be_visible()
    _portal_check(patient, base, root, "urgent-replied")


def _assert_conversation_post(
    request: Request, path: str, conversation: str, action: str
) -> None:
    assert request.method == "POST"
    assert request.url == path
    fields = parse_qs(request.post_data or "")
    assert fields.get("action") == [action]
    assert fields.get("conversation_id") == [conversation]
    assert fields.get("csrfmiddlewaretoken")


def _staff_conversation_storage(page: Page, inbox: str, urgent: str) -> None:
    """Staff may cache static assets, but no thread or clinical browser state."""
    assert observe_storage(page) == {"indexedDB": 0, "staticCacheOnly": True}
    state = page.evaluate("""() => ({
        local: Object.keys(localStorage),
        session: Object.entries(sessionStorage),
        notifications: 'Notification' in window ? Notification.permission : 'default'
    })""")
    assert state["local"] == []
    assert state["notifications"] == "default"
    session = state["session"]
    assert [key for key, _value in session] in ([], ["htmx-current-path-for-history"])
    paths = {urlsplit(inbox).path, urlsplit(urgent).path}
    assert all(value in paths for _key, value in session)


def _urgent_history(page: Page, inbox: str, urgent: str, conversation: str) -> None:
    """Inspect stored entries, including the POST selection's forward entry."""
    entries: list[str] = page.evaluate("navigation.entries().map(entry => entry.url)")
    assert set(entries) == {urgent, inbox}
    assert all(conversation not in entry for entry in entries)


def _open_urgent_conversation(page: Page, inbox: str, conversation: str) -> None:
    with page.expect_request(
        lambda request: request.url == inbox and request.method == "POST"
    ) as opened:
        click_to_navigate(
            page.locator("[data-urgent-concern]").get_by_role(
                "button", name=re.compile(gettext("Open conversation"))
            ),
            wait_until="load",
        )
    _assert_conversation_post(opened.value, inbox, conversation, "show")
    assert page.url == inbox
    expect(page.locator("[data-conversation][data-purpose]")).to_have_attribute(
        "data-conversation", conversation
    )
    expect(page.locator(".thread__item--in")).to_contain_text(URGENT_REPLY)


def _thread_text(page: Page) -> str:
    """The thread as read, with only its checked refresh minute made constant."""
    shell = page.locator(".messages-shell")
    stamp = shell.locator("[data-refreshed-at]")
    expect(stamp).to_be_visible()
    minute = stamp.inner_text()
    assert re.fullmatch(r"Atualizado às (?:[01]\d|2[0-3]):[0-5]\d", minute), minute
    text = shell.inner_text()
    assert text.count(minute) == 1
    return text.replace(minute, "[refresh minute]")


def _audit_urgent_thread(page: Page, base: str, root: Path, urgent: str) -> None:
    """Audit native output without enabling scripts in its functional context."""
    if page.context._impl_obj._options.get("javaScriptEnabled") is not False:
        report = check_page(page, base, root, "messages-urgent-thread-enhanced")
        assert report["violations"] == 0, report
        return
    browser = page.context.browser
    assert browser is not None
    conversation = page.locator("[data-conversation][data-purpose]").get_attribute(
        "data-conversation"
    )
    assert conversation is not None
    blocked: list[str] = []

    def scripts(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if route.request.resource_type == "script" and path != AXE_URL:
            blocked.append(path)
            route.abort()
        else:
            route.continue_()

    with browser.new_context(
        storage_state=page.context.storage_state(),
        viewport=page.viewport_size,
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        service_workers="block",
    ) as context:
        context.route("**/*", scripts)
        audit = context.new_page()
        audit.emulate_media(reduced_motion="reduce")
        goto_settled(audit, urgent, wait_until="load")
        _open_urgent_conversation(audit, page.url, conversation)
        draft = page.locator("#reply-body").input_value()
        audit.locator("#reply-body").fill(draft)
        expect(audit.locator("#reply-body")).to_have_value(draft)
        # Two server renders may fall in different minutes.
        assert _thread_text(audit) == _thread_text(page)
        assert blocked
        assert audit.evaluate("typeof htmx") == "undefined"
        report = check_page(audit, base, root, "messages-urgent-thread-native")
        assert report["violations"] == 0, report
        report.update(
            {
                "functional_context_javascript_enabled": False,
                "audit_context_application_scripts_blocked": True,
                "native_http_visible_text_equal": True,
                "native_reply_value_equal": True,
                "blocked_script_paths": sorted(set(blocked)),
            }
        )
        destination = root / "axe" / "messages-urgent-thread-native-replay.json"
        destination.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")
        destination.chmod(0o600)


def _reply_to_urgent(
    page: Page,
    base: str,
    staff: dict[str, str],
    root: Path,
    *,
    javascript: bool,
) -> None:
    """Open, refresh and answer through POST in enhanced and native browsers."""
    inbox = _inbox(staff, base)
    urgent = f"{base}/clinics/{staff['clinic_a']}/inbox/urgent/"
    concern = page.locator("[data-urgent-concern]")
    conversation = concern.locator('input[name="conversation_id"]').input_value()
    requests: list[str] = []
    history = [page.url]
    page.on("request", lambda request: requests.append(request.url))
    page.on(
        "framenavigated",
        lambda frame: history.append(frame.url) if frame == page.main_frame else None,
    )
    _open_urgent_conversation(page, inbox, conversation)
    _urgent_history(page, inbox, urgent, conversation)
    go_back_settled(page)
    assert page.url == urgent
    _urgent_history(page, inbox, urgent, conversation)
    # Re-submit the protected read instead of requiring a cached POST response.
    _open_urgent_conversation(page, inbox, conversation)
    if javascript:
        _settle_live_region(page)
    reply = "A equipe sintetica recebeu sua mensagem."
    page.locator("#reply-body").fill(reply)
    if javascript:
        with page.expect_response(
            lambda response: (
                response.url == inbox
                and response.request.method == "POST"
                and response.request.headers.get("hx-request") == "true"
            )
        ) as refreshed:
            page.evaluate("document.body.dispatchEvent(new CustomEvent('rt:poll'))")
        assert refreshed.value.status == OK
        _assert_conversation_post(refreshed.value.request, inbox, conversation, "show")
        expect(page.locator("#reply-body")).to_have_value(reply)
    width = 1280 if javascript else 375
    mode = "enhanced" if javascript else "native"
    _audit_urgent_thread(page, base, root, urgent)
    _capture(page, root, f"urgent-thread-{mode}", width)
    _staff_conversation_storage(page, inbox, urgent)
    with page.expect_request(
        lambda request: (
            request.url == inbox
            and request.method == "POST"
            and parse_qs(request.post_data or "").get("action") == ["send"]
        )
    ) as sent:
        _reply(page, reply)
    _assert_conversation_post(sent.value, inbox, conversation, "send")
    assert page.url == inbox
    assert all(conversation not in url for url in requests)
    assert all(conversation not in url for url in history)
    assert set(history) == {urgent, inbox}
    _urgent_history(page, inbox, urgent, conversation)
    _staff_conversation_storage(page, inbox, urgent)


def _decide_urgent(page: Page, base: str, staff: dict[str, str], root: Path) -> None:
    """The responsible physician acknowledges, then resolves, the one concern."""
    goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/inbox/")
    opener = page.get_by_role("link", name=re.compile(gettext("Open urgent concerns")))
    expect(opener).to_have_count(1)
    click_to_navigate(opener)
    assert page.url == f"{base}/clinics/{staff['clinic_a']}/inbox/urgent/"
    concern = page.locator("[data-urgent-concern]")
    expect(concern).to_have_count(1)
    expect(concern).to_have_attribute("data-urgent-state", "open")
    expect(page.locator("main")).not_to_contain_text(URGENT_REPLY)
    report = check_page(page, base, root, "messages-urgent-queue")
    assert report["violations"] == 0, report
    _capture(page, root, "urgent-queue", 1280)
    browser = register_storage_observer(page)
    assert browser is not None
    for javascript, width in ((True, 1280), (False, 375)):
        # A fresh tab's history contains only this urgent workflow, not setup.
        context = browser.new_context(
            storage_state=page.context.storage_state(),
            locale="pt-BR",
            timezone_id="Asia/Tokyo",
            viewport={"width": width, "height": 900},
            java_script_enabled=javascript,
        )
        try:
            thread_page = context.new_page()
            goto_settled(
                thread_page, f"{base}/clinics/{staff['clinic_a']}/inbox/urgent/"
            )
            _capture(thread_page, root, "urgent-queue-history", width)
            _reply_to_urgent(thread_page, base, staff, root, javascript=javascript)
        finally:
            context.close()
    goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/inbox/urgent/")
    click_to_navigate(
        concern.get_by_role("button", name=re.compile(gettext("Acknowledge")))
    )
    expect(page.locator("[data-urgent-saved]")).to_be_visible()
    expect(concern).to_have_attribute("data-urgent-state", "acknowledged")
    click_to_navigate(
        concern.get_by_role("button", name=re.compile(gettext("Mark resolved")))
    )
    expect(page.locator("[data-urgent-empty]")).to_be_visible()


def test_an_urgent_portal_reply_reaches_the_accountable_urgent_queue(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    directory = root / "messages"
    directory.mkdir(mode=0o700, exist_ok=True)
    operator = _organization_admin(staff)["id"]
    grant_messages(staff, operator, staff["receptionist_id"], directory)
    page = renewal_page
    sign_in_manager(page, base, staff, seed_manager(staff))
    _publish_coverage(page, base, staff, root)
    name = _new_name()
    _sign_in_receptionist(page, base, staff)
    enrollment = _register_patient(page, base, staff, name)
    code = _portal_access(staff, enrollment)
    _start_portal_thread(page, base, staff, name, directory)
    browser = page.context.browser
    assert browser is not None
    with _context(browser, 375) as patient_context:
        patient = patient_context.new_page()
        errors = _watch_errors(patient)
        _redeem(patient, base, staff["clinic_a"], code)
        _urgent_reply(patient, base, root)
        assert errors == []
    _sign_in_physician(page, base, staff)
    _decide_urgent(page, base, staff, root)
    assert _portal_inbound(staff, enrollment) == 1
