"""Deliver a real hint's response during a trusted browser action."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from playwright.sync_api import expect

from renewal.browser._navigation import expect_document, goto_settled
from renewal.browser._page_wait import wait_for_js
from renewal.browser.test_agenda import _agenda_path

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page, Request


def open_live_agenda(page: Page, base: str, staff: dict[str, str], day: str) -> str:
    """The subscription's initial reconciliation is not the test hint."""
    agenda = base + _agenda_path(staff, "day", day)
    with page.expect_response(
        lambda r: r.url == agenda and r.request.headers.get("hx-request") == "true"
    ):
        goto_settled(page, agenda)
    expect(page.locator("#agenda-shell")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    expect(page.locator(".htmx-request, .htmx-settling")).to_have_count(0)
    return agenda


def hold_answer(page: Page, action: str) -> None:
    """Delay consumption, not the request. Even a touchscreen tap is one driver call."""
    event = {"space": "keydown", "enter": "keydown", "submit": "submit"}.get(
        action, "pointerdown"
    )
    page.evaluate(
        """event => {
          const release = callback => {
            window.answerReady = true;
            window.addEventListener(event, e => {
              const form = e.target.closest("button")?.form;
              callback();
              if (event === "keydown") return;
              // The original control must survive until submit, even if a tap
              // would otherwise activate its replacement at the same position.
              const check = () =>
                console.debug(e.target.isConnected && (!form || form.isConnected)
                  ? "press-kept" : "press-lost");
              if (event === "submit") check();
              else window.addEventListener("submit", check, {once: true});
            }, {once: true});
          };
          const send = XMLHttpRequest.prototype.send;
          XMLHttpRequest.prototype.send = function(...args) {
            XMLHttpRequest.prototype.send = send;
            const load = this.onload;
            this.onload = e => release(() => load.call(this, e));
            return send.apply(this, args);
          };
          const text = Response.prototype.text;
          Response.prototype.text = async function() {
            const body = await text.call(this);
            await new Promise(release);
            return body;
          };
        }""",
        event,
    )


def wait_for_answer(page: Page) -> None:
    wait_for_js(page, "window.answerReady")


def press_below_update(button: Locator, action: str) -> None:
    """The answer lands at down. The browser must still submit the same form."""
    wait_for_answer(button.page)
    button.evaluate("""button => {
      window.submits = 0;
      button.form.addEventListener("submit", () => window.submits++);
    }""")
    if action == "touch":
        button.tap()
    else:
        button.click()
    assert button.page.evaluate("window.submits") == 1


def _key(button: Locator, action: str, commands: list[Request]) -> None:
    page = button.page
    field, value = button.evaluate("""b => {
      const fields = b.form.elements;
      const field = fields.appointment_id || fields.conversation_id || fields.day;
      const value = field.value;
      b.addEventListener('keydown', () => {
        if (document.activeElement === b && field.value === value)
          console.debug('press-focused');
      }, {capture:true, once:true});
      document.addEventListener('submit', () => console.debug('press-submit'), true);
      return [field.name,value];
    }""")
    assert value
    with expect_document(page):
        button.press(action.title())
    assert [r.method for r in commands] == ["POST"]
    assert parse_qs(commands[0].post_data or "")[field] == [value]


def release_after_replacement(button: Locator) -> None:
    """Space belongs to the old visit, never the one focused after a swap."""
    page = button.page
    wait_for_answer(page)
    button.focus()
    original = button.evaluate("""b => {
      window.original = b;
      window.submits = 0;
      document.addEventListener("submit", () => window.submits++, true);
      return b.form.elements.appointment_id.value;
    }""")
    commands: list[Request] = []
    page.on(
        "request", lambda r: commands.append(r) if r.is_navigation_request() else None
    )
    expect(button).to_be_focused()
    page.keyboard.down("Space")
    wait_for_js(page, "!window.original.isConnected")
    other = page.locator('button[value="arrive"]').nth(1)
    assert other.evaluate("b => b.form.elements.appointment_id.value") != original
    other.focus()
    expect(other).to_be_focused()
    page.keyboard.up("Space")
    assert page.evaluate("window.submits") == 0
    assert not commands


def press_once(button: Locator, action: str, *, hint: bool = False) -> None:
    """Count initial document requests only, not redirects or background POSTs."""
    page = button.page
    if hint:
        # Focus already in the form: a hint can move the target even without
        # issuing a request. Observe the press itself, including a real tap.
        button.focus()
        button.evaluate("""button => button.addEventListener("pointerdown", () => {
          const top = button.getBoundingClientRect().top;
          document.body.dispatchEvent(new CustomEvent("rt:poll"));
          button.addEventListener("click", () => {
            console.debug(button.getBoundingClientRect().top === top
              ? "press-kept" : "press-moved");
          }, {once: true});
        }, {once: true})""")
    else:
        wait_for_answer(page)
    commands: list[Request] = []
    presses: list[str] = []

    def record(request: Request) -> None:
        if request.is_navigation_request() and request.redirected_from is None:
            commands.append(request)

    page.on("request", record)
    page.on(
        "console",
        lambda msg: presses.append(msg.text) if msg.text.startswith("press-") else None,
    )
    if action in {"space", "enter"}:
        _key(button, action, commands)
        assert presses == ["press-focused", "press-submit"]
        return
    with expect_document(page):
        if action == "touch":
            button.tap()
        else:
            button.click()
    assert [request.method for request in commands] == ["POST"]
    assert presses == ["press-kept"]
