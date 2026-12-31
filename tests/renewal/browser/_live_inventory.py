"""Exercise outside presses on live worklists, messages and payments."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.translation import gettext

import renewal.browser.test_billing as billing
import renewal.browser.test_messages as messages
import renewal.browser.test_reception as reception
from renewal.browser._navigation import click_to_navigate, goto_settled
from renewal.browser.messages_support import grant_messages, message_body, seed_provider
from renewal.browser.test_agenda import _agenda_path, _sign_in_receptionist
from renewal.browser.test_availability import _sign_in_physician
from renewal.browser.test_encounter import press
from renewal.browser.test_passkeys import _organization_admin
from renewal.browser.test_patient_access import _redeem
from renewal.browser.test_retention import seed_manager, sign_in_manager

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Browser, Page, Request


def _outside(page: Page, selector: str, *, clock: bool = False) -> None:
    """Two hints during contact must cost zero pixels and just one later read."""
    page.bring_to_front()
    # Exclude the button's own 1px :active animation from the zero-pixel
    # measurement. No tolerance for a shift caused by an automatic update.
    page.emulate_media(reduced_motion="reduce")
    if not clock:
        messages._settle_live_region(page)
    button = page.locator(selector).first
    button.hover()
    page.evaluate("document.fonts.ready.then(() => true)")
    requests: list[Request] = []

    def record(request: Request) -> None:
        if (
            request.resource_type in {"xhr", "fetch"}
            and "/rt/stream" not in request.url
        ):
            requests.append(request)

    page.on("request", record)
    button.evaluate("""button => {
      const bounds = () => [button, ...document.querySelectorAll(
        'main button, main a, main [role=status], main .badge, main [data-inbox-count]'
      )].map(node => {
        const {x,y,width,height} = node.getBoundingClientRect();
        return [x,y,width,height];
      });
      button.addEventListener('pointerdown', () => {
        const initial = JSON.stringify(bounds());
        window.movements = 0;
        window.observeLayout = () => {
          if (!button.isConnected || JSON.stringify(bounds()) !== initial)
            window.movements++;
        };
        const changes = new MutationObserver(window.observeLayout);
        changes.observe(document.body, {subtree:true, childList:true, attributes:true,
                                        characterData:true});
        window.addEventListener('pointerup', () => changes.disconnect(), {once:true});
      }, {once:true});
    }""")
    page.mouse.down()
    try:
        if clock:
            page.clock.fast_forward(15000)
        else:
            page.evaluate("""() => {
              for (let i=0; i<2; i++)
                document.body.dispatchEvent(new CustomEvent('rt:poll'));
            }""")
        page.evaluate(reception.PAINTED_JS)
        assert page.evaluate("() => {observeLayout(); return movements}") == 0, selector
        assert not requests, selector
        with page.expect_response(
            lambda response: response.request in requests
        ) as caught:
            page.mouse.move(0, 0)
            page.mouse.up()
        assert caught.value.ok
        assert len(requests) == 1, selector
    finally:
        page.remove_listener("request", record)
        page.mouse.up()


def _desk(browser: Browser, base: str, staff: dict[str, str], root: Path) -> None:
    clinic = staff["clinic_a"]
    day = "2038-08-17"
    with browser.new_context() as desk, browser.new_context() as screen:
        page = desk.new_page()
        _sign_in_receptionist(page, base, staff)
        goto_settled(page, base + _agenda_path(staff, "day", day))
        _outside(page, ".agenda-step")
        goto_settled(page, f"{base}/scheduling/clinics/{clinic}/agenda/grid/{day}/")
        _outside(page, ".agenda-step")
        goto_settled(page, f"{base}/scheduling/clinics/{clinic}/reception/")
        reception._settle_board(page)
        _outside(page, ".nav-list .nav-link")
        page.locator("details").filter(
            has=page.get_by_text(gettext("Waiting display devices"), exact=True)
        ).locator("summary").click()
        click_to_navigate(
            page.get_by_role("button", name=gettext("Issue display token"), exact=True)
        )
        token = reception._issued_token(page)
        display = screen.new_page()
        display.clock.install()
        goto_settled(display, base + "/waiting-display/")
        display.locator("#display-token").fill(token)
        click_to_navigate(display.locator("form button"))
        _outside(display, "[data-display-pause]", clock=True)
        provider = seed_provider(staff)
        assert provider.deliver(page, base, message_body(messages.ADMINISTRATIVE)).ok
        operator = _organization_admin(staff)["id"]
        grant_messages(staff, operator, staff["receptionist_id"], root)
        goto_settled(page, messages._inbox(staff, base))
        _outside(page, "[data-start-panel] summary")
        messages._open_thread(page)
        _outside(page, "#free-reply button")


def _payment(browser: Browser, base: str, staff: dict[str, str]) -> None:
    payer = billing.seed_patient(staff, "Sintetico Inventario")
    with browser.new_context() as desk, browser.new_context() as portal:
        admin, patient = desk.new_page(), portal.new_page()
        sign_in_manager(admin, base, staff, seed_manager(staff))
        billing.create_charge(
            admin, billing.ledger_url(base, staff), payer["patient"], billing.AMOUNT
        )
        admin.clock.install()
        billing.issue_and_code(admin)
        _outside(admin, "#charge-cancel summary", clock=True)
        press(admin, "release")
        _redeem(patient, base, staff["clinic_a"], payer["code"])
        click_to_navigate(patient.locator("#charges-link"))
        patient.clock.install()
        click_to_navigate(patient.locator("[data-charge] a"))
        _outside(patient, ".billing-back, [data-portal-back-link]", clock=True)


def walk_pages(browser: Browser, base: str, staff: dict[str, str], root: Path) -> None:
    root.mkdir()
    _desk(browser, base, staff, root)
    _payment(browser, base, staff)
    with browser.new_context() as desk:
        physician = desk.new_page()
        _sign_in_physician(physician, base, staff)
        for path in ("today", "inbox"):
            goto_settled(physician, f"{base}/clinics/{staff['clinic_a']}/{path}/")
            _outside(physician, ".worklist-shortcuts summary")
