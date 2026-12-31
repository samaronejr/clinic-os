"""Interleave a real second desk's change with an unmoving contact."""

from __future__ import annotations

import re
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from renewal.browser._page_wait import wait_for_js
from renewal.browser.engines import held_contact, selected_engine

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Locator, Route


# Only Chromium offers separate touchscreen down/up through the driver.
ENDINGS = (
    ("held", "outside", "cancel", "tail")
    if selected_engine() == "chromium"
    else ("held",)
)


@contextmanager
def contact_on(
    button: Locator, replacement: str, ending: str, field: str = "appointment_id"
) -> Iterator[None]:
    """The real read is in flight before down; only its answer sees B."""
    page = button.page
    button.scroll_into_view_if_needed()
    x, y, original = button.evaluate(
        """(b, field) => {
          const r = b.getBoundingClientRect();
          const x = r.left + r.width / 2;
          // Two disappearing rows put the next candidate under the lower
          // part of Start conversation, not its centre.
          const y = r.top + (field === "enrollment_id" ? 31 : r.height / 2);
          const atPoint = () => document.elementFromPoint(x,y)
            ?.closest("button")?.form?.elements[field]?.value;
          const trace = window.contact = {atPoint, submits: []};
          document.addEventListener("submit", e =>
            trace.submits.push(e.target.elements[field]?.value), true);
          b.addEventListener("pointerdown", e => {trace.down = e}, {once:true});
          // Do not let a second hint replace the one read we are ordering.
          for (const kind of ['agenda','queue','messages','inbox'])
            window.addEventListener('rt:'+kind, e => e.stopPropagation(), true);
          document.addEventListener('htmx:afterRequest', () => {trace.done = true});
          const text = Response.prototype.text;
          Response.prototype.text = async function() {
            const result = await text.call(this);
            requestAnimationFrame(() => {trace.done = true});
            return result;
          };
          return [x, y, b.form.elements[field].value];
        }""",
        field,
    )
    assert original
    assert original != replacement
    page.clock.install()
    held: list[Route] = []
    posts: list[str] = []

    def intercept(route: Route) -> None:
        request = route.request
        if request.is_navigation_request():
            assert request.method == "POST"
            route.fulfill(status=204)
            posts.extend(parse_qs(request.post_data or "")[field])
        else:
            route.continue_()

    def hold(route: Route) -> None:
        held.append(route)

    refresh = re.compile(re.escape(page.url.split("?", 1)[0]) + r"(?:\?.*)?$")
    page.route("**/*", intercept)
    page.route(refresh, hold, times=1)
    with page.expect_request(refresh):
        page.evaluate("document.body.dispatchEvent(new CustomEvent('rt:poll'))")
    # A 204 keeps the original page. Firefox reports the document request
    # but not a navigation response for it. Check the actual submitted body.
    command = (
        page.expect_request(lambda r: r.is_navigation_request())
        if ending == "held"
        else nullcontext()
    )
    with command, held_contact(page, x, y):
        down = page.evaluate(
            "field => contact.down.target.closest('button').form.elements[field].value",
            field,
        )
        assert down == original
        yield
        with page.expect_response(refresh) as answer:
            held[0].continue_()
        assert answer.value.status == 200
        wait_for_js(page, "contact.done")
        if ending != "held":
            # Deliver the cancellation signal while the real finger is still
            # down. Moving the finger itself could turn the tap into a scroll.
            page.evaluate(
                """([ending, replacement]) => {
                  const down = contact.down;
                  const type = {outside:'pointermove',cancel:'pointercancel',
                                tail:'pointerup'}[ending];
                  contact.replacement = replacement;
                  window.dispatchEvent(new PointerEvent(type, {
                    pointerId: down.pointerId, pointerType: down.pointerType,
                    clientX: -5, clientY: -5, buttons: 0
                  }));
                }""",
                [ending, replacement],
            )
            if ending != "cancel":
                page.clock.fast_forward(5000 if ending == "outside" else 400)
            wait_for_js(page, "contact.atPoint() === contact.replacement")
    if ending == "held":
        wait_for_js(page, "contact.submits.length > 0")
    # Wait for the browser's release tasks, not a fixed delay. Never send a
    # write to the server, even when running against the faulty product.
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => done(true)))")
    expected = [original] if ending == "held" else []
    assert replacement not in posts, "POST sent for the replacement record"
    submitted = page.evaluate("contact.submits")
    assert replacement not in submitted, "Form submitted for the replacement record"
    assert submitted == expected
    assert posts == expected
