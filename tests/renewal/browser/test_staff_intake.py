"""Real-browser staff intake: find, register and retry, served as ``clinic_app``.

Owner access is confined to synthetic staff and registry setup. Every wait
subscribes to a navigation, a response, a held request or a DOM state, never
a timer. Captures contain synthetic names only.

Evidence grid: the two journey tests run once per matrix width (1280, 768 and
375) and name every capture ``<surface>-<state>-<width>``, so each state
(default, loading, success, long content, empty, error, conflict, denied) is
rendered and checked at all three widths and no capture overwrites another.
The reflow test adds 640 and 320 plus the preference scenes: forced colors,
reduced motion and a 1280px window at 200% browser zoom.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus
from uuid import uuid4

import psycopg
import pytest
from django.contrib.auth.hashers import make_password
from django.utils.translation import gettext, ngettext
from playwright.sync_api import expect

from interop.support import cpf
from renewal.browser._error_summary import (
    assert_links_reach_fields,
    assert_summary_leads_on,
)
from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import fixture_dsn, new_password
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    reload_settled,
    wait_for_signed_in,
)
from renewal.browser._page_wait import (
    await_autofocus,
    evaluate_all_js,
    evaluate_js,
    wait_for_js,
)
from renewal.browser._protected import encrypt
from renewal.browser.engines import (
    assert_only_refused_document_logged,
    full_page_screenshot,
    new_context,
)
from renewal.browser.test_workspace_navigation import ENLARGE_JS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        Dialog,
        Locator,
        Page,
        Request,
        Route,
        ViewportSize,
    )

CLINIC_A = "Clínica Vila Mariana"
CLINIC_B = "Clínica Vila Olímpia"
SEEDED = 30  # "Marina Sintética Pnnn" enrollments in clinic A
PAGE_SIZE = 25
LONG_NAME = (
    "Maria Aparecida Conceição dos Santos Oliveira Ferreira de Albuquerque Sintética"
)
UNBROKEN_NAME = "Wolfeschlegelsteinhausenbergerdorff Sintética"
FOREIGN_NAME = "Marina Sintética Estrangeira"
WIDTHS = (1280, 768, 640, 375, 320)
MATRIX_WIDTHS = (1280, 768, 375)
ZOOM_WINDOW = 1280  # physical window width behind the 200% zoom scene
ZOOM_FACTOR = 2
OK = 200
SEE_OTHER = 303
NOT_FOUND = 404
MIN_TARGET_PX = 44
TABLE_FROM = 768  # narrower, a row takes two lines
LINE_GAP_PX = 24
FORM_MAX_PX = 640
MIN_LETTERS = 3
LITTLE_ROOM: tuple[tuple[ViewportSize, dict[str, str]], ...] = (
    ({"width": 1280, "height": 900}, {"zoom": "2"}),
    ({"width": 1280, "height": 900}, {"fontSize": "200%"}),
    ({"width": 375, "height": 812}, {"fontSize": "200%"}),
    ({"width": 320, "height": 640}, {}),
    ({"width": 768, "height": 1024}, {}),
)
NAVY = "rgb(15, 45, 58)"
PRIMARY = "rgb(0, 122, 135)"
SUNKEN = "rgb(231, 237, 240)"  # button-disabled background
SEARCH_FORM = "#patient-search-form"
SEARCH = f"{SEARCH_FORM} button[type=submit]"
REGISTER_FORM = "#patient-create-panel form"
REGISTER = "#patient-create-panel button[type=submit]"
REGISTER_LINK = ".page-head a.button--secondary"
DOCUMENT = "#patient-search-document"
ROWS = ".intake-table tbody tr"
ACTION = ".intake-actions > form button"
# Under the shell's bars, the windows where a long row ran under the bottom bar while
# a wider substitute font drew its names: a phone, and a tablet lying low.
BAR_WINDOWS = {375: 900, 768: 667}
FONTS_JS = "() => document.fonts.ready.then(fonts => Array.from(fonts, f => f.status))"
DESK_ACTIONS = ("Registry", "Contacts", "Access", "Questionários", "Patient timeline")
ROW_BOXES_JS = """
(row) => ['th', 'td[data-label]', '.intake-actions > form button', 'summary'].map(
  (part) => {
    const {left, top, right, bottom} = row.querySelector(part).getBoundingClientRect();
    return {left, top, right, bottom};
  })
"""
# The words of an element that take more than one line, and how many letters the
# shortest line of such a word keeps.
BROKEN_WORDS_JS = """
(cells) => cells.flatMap((cell) => {
  const texts = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
  const broken = [];
  while (texts.nextNode()) {
    const {currentNode} = texts;
    for (const {0: word, index} of currentNode.data.matchAll(/\\S+/g)) {
      const lines = new Map();
      for (let at = index; at < index + word.length; at += 1) {
        const letter = document.createRange();
        letter.setStart(currentNode, at);
        letter.setEnd(currentNode, at + 1);
        const top = Math.round(letter.getBoundingClientRect().top);
        lines.set(top, (lines.get(top) || 0) + 1);
      }
      if (lines.size > 1) broken.push([word, Math.min(...lines.values())]);
    }
  }
  return broken;
})
"""
MARKUP_JS = "() => document.documentElement.outerHTML"
LEFT_BEHIND_JS = """
() => JSON.stringify([location.href, document.title, history.state,
  {...localStorage}, {...sessionStorage}])
"""
FORMS = {"search": (SEARCH_FORM, SEARCH), "register": (REGISTER_FORM, REGISTER)}
PROGRESS = "#intake-progress"
STATUS = "#patient-results-status"
ALERT = "#intake-errors"
SETTLED_JS = (
    "!document.querySelector('.htmx-request, .htmx-settling, .htmx-added,"
    ' [aria-busy="true"]\')'
)
BUSY_JS = """
async ([form, button]) => {
  const f = document.querySelector(form);
  const b = document.querySelector(button);
  const p = document.querySelector('#intake-progress');
  // The disabled look transitions for --duration-1; record it settled.
  await Promise.all(b.getAnimations().map((animation) => animation.finished));
  const fs = getComputedStyle(f);
  const bs = getComputedStyle(b);
  const ps = getComputedStyle(p);
  return {
    aria_busy: f.getAttribute('aria-busy'),
    form_cursor: fs.cursor,
    form_border: fs.borderTopColor,
    button_disabled: b.disabled,
    button_cursor: bs.cursor,
    button_background: bs.backgroundColor,
    progress_text: p.textContent.trim(),
    progress_classes: p.className,
    progress_display: ps.display,
    progress_visibility: ps.visibility,
    progress_opacity: ps.opacity,
  };
}
"""
POST_SET = {OK, 204, 302, SEE_OTHER}
BLANK = "Submit a search to list patients."


@pytest.fixture(scope="session")
def intake_staff(renewal_base_url: str) -> dict[str, str]:
    """Seed a clinic-A receptionist, a registry in A and one patient in clinic B.

    Session scope: every test counts rows of this one registry.
    """
    del renewal_base_url  # The runner fixture rejects use outside its lifecycle.
    values = {
        "dsn": fixture_dsn(),
        "clinic_a": os.environ["CLINIC_RENEWAL_CLINIC_ID"],
        "clinic_b": str(uuid4()),
        "organization": os.environ["CLINIC_RENEWAL_ORGANIZATION_ID"],
        "receptionist": f"recepcao-{uuid4().hex[:8]}",
        "receptionist_id": str(uuid4()),
        "password": new_password(),
    }
    registry = [
        (
            values["clinic_a"],
            f"Marina Sintética P{index:03d}",
            f"1990-01-{1 + index % 27:02d}",
        )
        for index in range(SEEDED)
    ]
    registry += [
        (values["clinic_a"], "Marina Sintética P000", "1975-06-15"),
        (values["clinic_a"], LONG_NAME, "1958-11-30"),
        (values["clinic_a"], UNBROKEN_NAME, "1970-02-01"),
        (values["clinic_b"], FOREIGN_NAME, "1988-03-12"),
    ]
    with psycopg.connect(values["dsn"]) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [values["organization"]],
        )
        connection.execute(
            "UPDATE clinic_app.identity_clinic SET name = %s WHERE id = %s",
            [CLINIC_A, values["clinic_a"]],
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_clinic "
            "(id, organization_id, name, crm_uf, timezone) "
            "VALUES (%s, %s, %s, 'SP', 'America/Sao_Paulo')",
            [values["clinic_b"], values["organization"], CLINIC_B],
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_user "
            "(id, username, password, email, first_name, last_name, is_active, "
            "is_staff, is_superuser, date_joined) "
            "VALUES (%s, %s, %s, %s, '', '', true, false, false, now())",
            [
                values["receptionist_id"],
                values["receptionist"],
                make_password(values["password"]),
                f"{values['receptionist']}@intake.invalid",
            ],
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_userclinicrole "
            "(id, user_id, organization_id, clinic_id, role, "
            "workflow_bundle_version) VALUES (%s, %s, %s, %s, 'receptionist', 1)",
            [
                str(uuid4()),
                values["receptionist_id"],
                values["organization"],
                values["clinic_a"],
            ],
        )
        for clinic_id, name, birth_date in registry:
            patient_id = str(uuid4())
            connection.execute(
                "INSERT INTO clinic_app.intake_patient "
                "(id, organization_id, full_name, birth_date, created_at) "
                "VALUES (%s, %s, %s, %s, now())",
                [
                    patient_id,
                    values["organization"],
                    encrypt(connection, "intake.patient.full_name", name.encode()),
                    encrypt(
                        connection,
                        "intake.patient.birth_date",
                        birth_date.encode("ascii"),
                    ),
                ],
            )
            connection.execute(
                "INSERT INTO clinic_app.intake_patientclinicenrollment "
                "(id, organization_id, clinic_id, patient_id, idempotency_key, "
                "create_fingerprint, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, now())",
                [
                    str(uuid4()),
                    values["organization"],
                    clinic_id,
                    patient_id,
                    str(uuid4()),
                    secrets.token_bytes(32),
                ],
            )
    return values


@pytest.fixture
def intake_browser(renewal_page: Page) -> Browser:
    browser = renewal_page.context.browser
    assert browser is not None
    return browser


@pytest.fixture(params=MATRIX_WIDTHS, ids=[f"{width}px" for width in MATRIX_WIDTHS])
def journey(request: pytest.FixtureRequest, intake_browser: Browser) -> Iterator[Page]:
    """One pt-BR context per matrix width; tests read the width back from the page."""
    # Routed requests: WebKit's route() misses service-worker-controlled
    # pages (engines.py, Request interception).
    context = intake_browser.new_context(
        locale="pt-BR",
        viewport={"width": int(request.param), "height": 900},
        service_workers="block",
    )
    page = context.new_page()
    page.set_default_timeout(20_000)
    yield page
    context.close()


def _width(page: Page) -> int:
    size = page.viewport_size
    assert size is not None
    return size["width"]


def _watch_errors(page: Page) -> list[str]:
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda message: (
            errors.append(message.text) if message.type == "error" else None
        ),
    )
    return errors


def _capture(page: Page, root: Path, name: str, *, full_page: bool = True) -> str:
    destination = root / "staff-intake" / f"{name}.png"
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    if full_page:
        return ", ".join(path.name for path in full_page_screenshot(page, destination))
    page.screenshot(path=str(destination))
    destination.chmod(0o600)
    return destination.name


def _submit(page: Page, selector: str) -> int:
    """Click one submit control and wait for its POST plus the HTMX settle.

    Every form here posts to the page it stands on: what was typed is in no address.
    """
    here = page.url.partition("#")[0]
    with page.expect_response(
        lambda response: response.request.method == "POST"
    ) as received:
        page.locator(selector).click()
    assert received.value.status in POST_SET, received.value.status
    assert received.value.request.url == here
    wait_for_js(page, SETTLED_JS)
    return received.value.status


def _search(page: Page, query: str, *, birth_date: str = "") -> None:
    page.locator("#id_q").fill(query)
    page.locator("#id_birth_date").fill(birth_date)
    _submit(page, SEARCH)


@contextlib.contextmanager
def _observed_in_flight(
    page: Page, path: str, surface: str, root: Path
) -> Iterator[dict[str, object]]:
    """Hold the next POST to ``path`` while its busy state is recorded and captured.

    The route handler runs while the request is paused, so what it records is
    the in-flight state by construction; the handler releases the request in
    its ``finally`` and the caller asserts on the record once the response or
    navigation it subscribed to has arrived. The capture is named
    ``<surface>-loading-<width>``.
    """
    observed: dict[str, object] = {}
    form, button = FORMS[surface]

    def hold(route: Route) -> None:
        if route.request.method != "POST" or observed:
            route.continue_()
            return
        try:
            observed.update(page.evaluate(BUSY_JS, [form, button]))
            observed["capture"] = _capture(
                page, root, f"{surface}-loading-{_width(page)}"
            )
        finally:
            route.continue_()

    page.route(f"**{path}", hold)
    try:
        yield observed
    finally:
        page.unroute(f"**{path}", hold)


def _assert_busy(busy: dict[str, object], label: str) -> None:
    """The recorded in-flight state: ``aria-busy``, a disabled action and words."""
    assert busy["aria_busy"] == "true", busy
    assert busy["form_cursor"] == "progress", busy
    assert busy["button_disabled"] is True, busy
    assert busy["button_cursor"] == "not-allowed", busy
    assert busy["button_background"] == SUNKEN, busy
    assert busy["progress_text"] == label, busy
    assert "htmx-request" in str(busy["progress_classes"]).split(), busy
    # The indicator is a flex item, so its `inline-flex` computes to `flex`.
    assert busy["progress_display"] != "none", busy
    assert busy["progress_visibility"] == "visible", busy
    assert busy["progress_opacity"] == "1", busy


def _search_in_flight(
    page: Page, patients: str, query: str, root: Path
) -> dict[str, object]:
    """Search once with the POST held: the panel is busy and says so, then settles."""
    page.locator("#id_q").fill(query)
    page.locator("#id_birth_date").fill("")
    with (
        _observed_in_flight(page, patients, "search", root) as busy,
        page.expect_response(
            lambda response: response.request.method == "POST"
        ) as received,
    ):
        page.locator(SEARCH).click()
    assert received.value.status == OK
    wait_for_js(page, SETTLED_JS)
    _assert_busy(busy, gettext("Searching…"))
    assert busy["form_border"] == PRIMARY, busy  # .panel[aria-busy="true"]
    expect(page.locator(SEARCH)).to_be_enabled()
    expect(page.locator(PROGRESS)).to_be_hidden()
    return busy


def _sign_in(page: Page, base_url: str, staff: dict[str, str]) -> None:
    goto_settled(page, f"{base_url}/auth/login/")
    await_autofocus(page.locator("#id_username"))
    page.locator("#id_username").fill(staff["receptionist"])
    page.locator("#id_password").fill(staff["password"])
    click_to_navigate(page.locator("button[type=submit]"))
    wait_for_signed_in(page)


def _focused(page: Page) -> str:
    return str(
        page.evaluate(
            "document.activeElement && (document.activeElement.id"
            " || document.activeElement.className || document.activeElement.tagName)"
        )
    )


def _ring(page: Page) -> dict[str, str]:
    return dict(
        page.evaluate(
            "(() => { const s = getComputedStyle(document.activeElement);"
            " return {style: s.outlineStyle, width: s.outlineWidth,"
            " color: s.outlineColor}; })()"
        )
    )


def _no_overflow(page: Page) -> bool:
    return bool(evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth"))


def _row_names(page: Page) -> list[str]:
    names = page.locator(".intake-table tbody th").all_inner_texts()
    return [name.strip() for name in names]


def _csrf(page: Page) -> str:
    value = page.locator("input[name=csrfmiddlewaretoken]").first.get_attribute("value")
    assert value
    return value


def _status_text(total: int, page_number: int, pages: int) -> str:
    count = ngettext(
        "%(total)s matching patient.", "%(total)s matching patients.", total
    ) % {"total": total}
    where = gettext("Page %(page)s of %(pages)s.") % {
        "page": page_number,
        "pages": pages,
    }
    return f"{count} {where}"


def _assert_autofocus_target(page: Page, element_id: str) -> None:
    """The one autofocus candidate is the named element, focusable by script."""
    candidates = page.locator("[autofocus]")
    expect(candidates).to_have_count(1)
    expect(candidates).to_have_id(element_id)
    expect(candidates).to_have_attribute("tabindex", "-1")


def _remove_attribute(page: Page, selector: str, attribute: str) -> None:
    """Lift one native constraint so the server-side validation is exercised."""
    page.locator(selector).evaluate(
        "(element, name) => element.removeAttribute(name)", attribute
    )


# --------------------------------------------------------------------------
# Happy journey steps
# --------------------------------------------------------------------------


def _open_blank_search(page: Page, base_url: str, patients: str, root: Path) -> None:
    goto_settled(page, f"{base_url}{patients}")
    expect(page.locator(".nav-clinic")).to_contain_text(CLINIC_A)
    expect(page.locator("h1")).to_have_text(gettext("Patient search"))
    expect(page.locator(".eyebrow")).to_have_count(0)
    expect(page.locator(STATUS)).to_have_text(gettext(BLANK))
    expect(page.locator(".intake-table")).to_have_count(0)
    expect(page.locator("#id_identifier_value")).to_be_hidden()
    assert _no_overflow(page)
    _capture(page, root, f"search-blank-{_width(page)}")


def _register_and_land(
    page: Page, patients: str, name: str, root: Path
) -> dict[str, object]:
    """Register through the secondary action, hold the POST, land on the notice."""
    width = _width(page)
    click_to_navigate(page.locator(REGISTER_LINK))
    expect(page.locator("h1")).to_have_text(gettext("Register a patient"))
    assert _no_overflow(page)
    _capture(page, root, f"register-blank-{width}")
    page.locator("#id_full_name").fill(name)
    # Each width shares one clinic. Use different birthdays for distinct
    # patients, and the same one for the deliberate duplicate below.
    page.locator("#id_birth_date").fill(_birthday(width))
    with (
        _observed_in_flight(page, f"{patients}new/", "register", root) as busy,
        expect_document(page),
    ):
        page.locator(REGISTER).click()
    page.wait_for_url(f"**{patients}")
    _assert_busy(busy, gettext("Registering…"))
    notice = page.locator("#intake-registered")
    expect(notice).to_have_attribute("role", "status")
    expect(notice).to_contain_text(gettext("Patient registered"))
    body = page.content()
    assert name not in body
    assert "1990" not in body
    expect(page.locator(".nav-clinic")).to_contain_text(CLINIC_A)
    assert _no_overflow(page)
    _capture(page, root, f"search-registered-{width}")
    # Reload: the notice is consumed once and the search stays blank.
    reload_settled(page)
    expect(page.locator("#intake-registered")).to_have_count(0)
    expect(page.locator(STATUS)).to_have_text(gettext(BLANK))
    return busy


def _birthday(width: int) -> str:
    return f"1990-05-{17 + MATRIX_WIDTHS.index(width):02d}"


def _find_across_pages(
    page: Page, base_url: str, patients: str, name: str, root: Path
) -> dict[str, object]:
    """Find the new patient, then walk a two-page registry by keyboard."""
    width = _width(page)
    status = page.locator(STATUS)
    busy = _search_in_flight(page, patients, name, root)
    expect(status).to_have_text(_status_text(1, 1, 1))
    assert _row_names(page) == [name]
    _assert_row_seen(page.locator(ROWS))
    total = SEEDED + 1  # the seeded registry plus the same-name duplicate
    _search(page, "Marina Sintética")
    expect(status).to_have_text(_status_text(total, 1, 2))
    assert _focused(page) == "patient-results-status"
    names = _row_names(page)
    assert len(names) == PAGE_SIZE
    assert names == sorted(names, key=str.casefold)
    expect(page.locator(".table-scroll")).to_have_attribute(
        "aria-labelledby", "patient-results-caption"
    )
    page.keyboard.press("Tab")
    assert _focused(page) == "table-scroll"
    page.keyboard.press("Tab")
    first_action = str(page.evaluate("document.activeElement.textContent"))
    assert first_action.startswith(gettext("Book appointment"))
    assert first_action.endswith(gettext("for %(name)s") % {"name": names[0]})
    ring = _ring(page)
    assert ring["style"] == "solid"
    assert ring["color"] == NAVY
    assert _no_overflow(page)
    _capture(page, root, f"search-results-focused-{width}")
    _walk_the_other_actions(page, root)

    # Second page by keyboard: query and page travel in the body, never the URL.
    page.locator(".intake-pagination button").last.focus()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.request.post_data is not None
            and "page=2" in response.request.post_data
        )
    ) as second:
        page.keyboard.press("Enter")
    assert second.value.status == OK
    wait_for_js(page, SETTLED_JS)
    expect(status).to_have_text(_status_text(total, 2, 2))
    assert _focused(page) == "patient-results-status"
    assert len(_row_names(page)) == total - PAGE_SIZE
    assert page.url == f"{base_url}{patients}"
    assert _no_overflow(page)
    _capture(page, root, f"search-page-2-{width}")

    # Reload after a body-only search: no stale result and no query in the URL.
    reload_settled(page)
    assert page.url == f"{base_url}{patients}"
    expect(page.locator(".intake-table")).to_have_count(0)
    expect(status).to_have_text(gettext(BLANK))
    return {"total": total, "search_in_flight": busy}


def _walk_the_other_actions(page: Page, root: Path) -> None:
    """From the first action, Tab and Space reach every other one of the row.

    The list opens inside its row: nothing of the row moves, and it never lies over
    the control that has the focus, in this row or the next.
    """
    first, second = page.locator(ROWS).nth(0), page.locator(ROWS).nth(1)
    summary, others = first.locator("summary"), first.locator("details button")
    closed = evaluate_js(first, ROW_BOXES_JS)
    page.keyboard.press("Tab")
    expect(summary).to_be_focused()
    assert _ring(page)["style"] == "solid"
    page.keyboard.press("Space")
    expect(others).to_have_count(len(DESK_ACTIONS))
    _assert_row_seen(first)
    opened = evaluate_js(first, ROW_BOXES_JS)
    top = opened[0]["top"] - closed[0]["top"]  # the page may have scrolled
    for before, after in zip(closed, opened, strict=True):
        assert (after["left"], after["right"]) == (before["left"], before["right"])
        assert after["top"] - before["top"] == pytest.approx(top, abs=1)
    for control, label in zip(others.all(), DESK_ACTIONS, strict=True):
        page.keyboard.press("Tab")
        expect(control).to_be_focused()
        assert_seen(control, gettext(label))
    page.keyboard.press("Tab")
    expect(second.locator(ACTION)).to_be_focused()
    assert_seen(second.locator(ACTION), gettext("Book appointment"))
    assert _no_overflow(page)
    _capture(page, root, f"search-more-actions-{_width(page)}")
    labels = ("More actions", *DESK_ACTIONS)
    for control, label in reversed(
        [*zip((summary, *others.all()), labels, strict=True)]
    ):
        page.keyboard.press("Shift+Tab")
        expect(control).to_be_focused()
        assert_seen(control, gettext(label))
    page.keyboard.press("Space")
    expect(others.first).to_be_hidden()


def _assert_row_seen(row: Locator) -> None:
    """In the window as it stands: who it is, when they were born, what to press."""
    assert_seen(row.locator("th, td[data-label]"))
    assert_seen(row.locator(ACTION), gettext("Book appointment"))
    assert_seen(row.locator("summary"), gettext("More actions"))


def _open_document_search(page: Page) -> None:
    page.locator(f"{DOCUMENT} > summary").click()
    expect(page.locator("#id_identifier_value")).to_be_visible()


def _find_by_document_and_both_names(
    page: Page, base_url: str, patients: str, root: Path
) -> tuple[str, ...]:
    """A person with a social name is found by CPF and shown with both names.

    The number stays in its field alone, and is gone once staff clear it. Return what
    was typed.
    """
    mark = uuid4().hex[:4]
    social, legal = f"Bianca Sintética {mark}", f"Bernardo Sintético {mark}"
    birth = f"1996-04-{17 + MATRIX_WIDTHS.index(_width(page)):02d}"
    number = cpf(uuid4().int % 10**9)
    goto_settled(page, f"{base_url}{patients}new/")
    page.locator("#id_full_name").fill(legal)
    page.locator("#id_social_name").fill(social)
    page.locator("#id_birth_date").fill(birth)
    page.locator("#id_identifier_value").fill(number)
    with expect_document(page):
        page.locator(REGISTER).click()
    page.wait_for_url(f"**{patients}")
    typed = (number, social, legal, birth)
    # Under the notice of the registration, then on a fresh page.
    for fresh in (False, True):
        if fresh:
            goto_settled(page, page.url)
        _open_document_search(page)
        page.locator("#id_identifier_kind").select_option("cpf")
        page.locator("#id_identifier_value").fill(number)
        # Closed over its values, the part opens again with the answer.
        page.locator(f"{DOCUMENT} > summary").click()
        expect(page.locator("#id_identifier_value")).to_be_hidden()
        _submit(page, SEARCH)
        expect(page.locator("#id_identifier_value")).to_be_visible()
        expect(page.locator("#id_identifier_value")).to_have_value(number)
        assert _focused(page) == "patient-results-status"
        expect(page.locator(f"{ROWS} th")).to_have_text(
            f"{social}{gettext('Legal name:')} {legal}"
        )
        _assert_row_seen(page.locator(ROWS))
        behind = str(evaluate_js(page, LEFT_BEHIND_JS))
        assert [value for value in typed if value in behind] == []
        assert number not in str(evaluate_js(page, MARKUP_JS))
    _capture(page, root, f"search-document-{_width(page)}")

    page.locator("#id_identifier_kind").select_option("")
    page.locator("#id_identifier_value").fill("")
    page.locator(f"{DOCUMENT} > summary").click()
    _search(page, social)
    expect(page.locator(f"{ROWS} th")).to_contain_text(social)
    expect(page.locator("#id_identifier_value")).to_be_hidden()
    assert number not in str(evaluate_js(page, MARKUP_JS))
    return typed


def _correct_during_a_slow_document_search(page: Page, patients: str) -> None:
    """The answer about a mistyped number leaves its correction alone.

    It still shows the error, in a part that was closed meanwhile too, and the next
    answer takes it away.
    """
    value, right = page.locator("#id_identifier_value"), cpf(uuid4().int % 10**9)

    def hold(route: Route) -> None:
        if route.request.method == "POST":
            value.fill(right)
            page.locator(f"{DOCUMENT} > summary").click()
        route.continue_()

    goto_settled(page, page.url)
    _open_document_search(page)
    page.locator("#id_identifier_kind").select_option("cpf")
    value.fill("123")
    page.route(f"**{patients}", hold)
    try:
        _submit(page, SEARCH)
    finally:
        page.unroute(f"**{patients}", hold)
    error = gettext("Enter a valid document number.")
    expect(value).to_be_visible()
    expect(value).to_have_value(right)
    expect(page.locator("#id_identifier_kind")).to_have_value("cpf")
    expect(page.locator("#id_identifier_value_error")).to_have_text(error)
    expect(value).to_have_accessible_description(re.compile(re.escape(error)))
    expect(page.locator(f"{ALERT} a")).to_have_attribute("href", "#id_identifier_value")
    _submit(page, SEARCH)
    expect(page.locator(".intake-empty")).to_be_visible()
    expect(value).to_have_value(right)
    expect(page.locator(".field-error, .field--error")).to_have_count(0)
    page.locator("#id_identifier_kind").select_option("")
    value.fill("")


def _type_during_a_slow_search(page: Page, patients: str) -> None:
    """A search by name leaves alone what a person types into the other part."""

    def hold(route: Route) -> None:
        if route.request.method == "POST":
            _open_document_search(page)
            page.locator("#id_identifier_value").fill("529")
        route.continue_()

    goto_settled(page, page.url)
    page.route(f"**{patients}", hold)
    try:
        _search(page, "Marina Sintética P001")
    finally:
        page.unroute(f"**{patients}", hold)
    assert _row_names(page) == ["Marina Sintética P001"]
    expect(page.locator("#id_identifier_value")).to_be_visible()
    expect(page.locator("#id_identifier_value")).to_have_value("529")
    page.locator("#id_identifier_value").fill("")


def _disambiguate_same_name(page: Page) -> None:
    """Same-name patients are told apart by the birth date cell only."""
    status = page.locator(STATUS)
    _search(page, "Marina Sintética P000")
    assert _row_names(page) == ["Marina Sintética P000", "Marina Sintética P000"]
    assert_seen(page.locator(ROWS).locator("th, td[data-label]"))
    dates = page.locator(".intake-table tbody td[data-label]").all_inner_texts()
    assert sorted(date.split(": ")[-1] for date in dates) == [
        "01/01/1990",
        "15/06/1975",
    ]
    _search(page, "Marina Sintética P000", birth_date="1975-06-15")
    assert _row_names(page) == ["Marina Sintética P000"]
    expect(status).to_have_text(_status_text(1, 1, 1))
    assert "1975" not in status.inner_text()
    assert "1975" not in page.locator("caption").inner_text()


def _book_handoff(page: Page, name: str, root: Path) -> None:
    """The row action posts the enrollment and the booking names the patient."""
    _search(page, name)
    click_to_navigate(page.locator(".intake-table tbody button").first)
    assert page.url.endswith("/appointments/new/")
    assert "?" not in page.url
    expect(page.locator("#booking-patient")).to_have_text(name)
    expect(page.locator(".nav-clinic")).to_contain_text(CLINIC_A)
    _capture(page, root, f"booking-handoff-{_width(page)}", full_page=False)


def test_receptionist_registers_and_finds_a_patient_across_pagination_and_reload(
    journey: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    intake_staff: dict[str, str],
    browser_report: dict[str, object],
) -> None:
    page = journey
    width = _width(page)
    root = renewal_artifact_root
    errors = _watch_errors(page)
    addresses: list[str] = []
    page.on("request", lambda request: addresses.append(unquote_plus(request.url)))
    patients = f"/intake/clinics/{intake_staff['clinic_a']}/patients/"
    helena = f"Helena Souza Batista {uuid4().hex[:4]}"
    _sign_in(page, renewal_base_url, intake_staff)
    _open_blank_search(page, renewal_base_url, patients, root)
    registering = _register_and_land(page, patients, helena, root)
    _check_short_name_and_duplicate(page, patients, helena)
    goto_settled(page, f"{renewal_base_url}{patients}")
    found = _find_across_pages(page, renewal_base_url, patients, helena, root)
    _disambiguate_same_name(page)
    typed = _find_by_document_and_both_names(page, renewal_base_url, patients, root)
    _type_during_a_slow_search(page, patients)
    _correct_during_a_slow_document_search(page, patients)
    _book_handoff(page, helena, root)
    assert not errors
    seen = [
        value
        for value in (helena, "Marina Sint", *typed)
        if any(value in address for address in addresses)
    ]
    assert seen == []
    assert f"{renewal_base_url}{patients}" in addresses
    checks = browser_report["checks"]
    assert isinstance(checks, list)
    checks.append(
        {
            "surface": "staff-intake",
            "width": width,
            "assertion": "blank search, register with the POST held (busy state),"
            " completion notice, find with the POST held (busy state), pagination,"
            " reload, same-name disambiguation, keyboard focus order, other actions of"
            " a row by keyboard, search by document, both names, typing and correcting"
            " during a slow search, booking handoff",
            "page_size": PAGE_SIZE,
            "total": found["total"],
            "in_flight": {
                "register": registering,
                "search": found["search_in_flight"],
            },
            "console_errors": errors,
        }
    )


def _check_short_name_and_duplicate(page: Page, patients: str, helena: str) -> None:
    """Find a noncontiguous name and open the original instead of creating twice."""
    _search(page, "Helena Batista")
    assert helena in _row_names(page)
    _search(page, "bat HÉL")
    assert helena in _row_names(page)
    assert page.url.endswith(patients)
    click_to_navigate(page.locator(REGISTER_LINK))
    page.locator("#id_full_name").fill("Helena Batista")
    birth = _birthday(_width(page))
    page.locator("#id_birth_date").fill(birth)
    assert _submit(page, REGISTER) == OK
    notice = page.locator("#patient-duplicate-warning")
    expect(notice).to_contain_text(helena)
    expect(notice).to_contain_text("/".join(reversed(birth.split("-"))))
    expect(page.get_by_role("button", name=gettext("Register anyway"))).to_be_visible()
    leaving = _allow_leaving_registration(page)
    click_to_navigate(notice.locator("form button"))
    assert leaving == ["beforeunload"]
    expect(page.locator("main")).to_contain_text(helena)


def _allow_leaving_registration(page: Page) -> list[str]:
    leaving: list[str] = []

    def accept(dialog: Dialog) -> None:
        leaving.append(dialog.type)
        dialog.accept()

    page.once("dialog", accept)
    return leaving


def _registrations(staff: dict[str, str], key: str) -> int:
    with psycopg.connect(staff["dsn"]) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = connection.execute(
            "SELECT count(*) FROM clinic_app.intake_patientclinicenrollment "
            "WHERE clinic_id = %s AND idempotency_key = %s",
            [staff["clinic_a"], key],
        ).fetchone()
        assert row is not None
        return int(row[0])


@pytest.mark.parametrize("scripts", [True, False], ids=["enhanced", "native"])
def test_only_an_explicit_override_registers_a_duplicate(
    intake_browser: Browser,
    renewal_base_url: str,
    intake_staff: dict[str, str],
    scripts: bool,
) -> None:
    url = f"{renewal_base_url}/intake/clinics/{intake_staff['clinic_a']}/patients/new/"
    # No word in common with the other case, whose edited day is this one.
    name = f"{uuid4().hex[:6]} {uuid4().hex[:6]}"
    birth = "1982-06-11" if scripts else "1982-06-12"
    with intake_browser.new_context(locale="pt-BR", java_script_enabled=scripts) as ctx:
        page = ctx.new_page()
        _sign_in(page, renewal_base_url, intake_staff)
        field = page.locator("#id_full_name")
        goto_settled(page, url)
        field.fill(name)
        page.locator("#id_birth_date").fill(birth)
        click_to_navigate(page.locator(REGISTER))
        expect(page.locator("#intake-registered")).to_be_visible()

        goto_settled(page, url)
        field.fill(f"{name} Segunda")
        page.locator("#id_birth_date").fill(birth)
        key = page.locator("input[name=idempotency_key]").input_value()
        if scripts:
            assert _submit(page, REGISTER) == OK
        else:
            click_to_navigate(page.locator(REGISTER))
        warning = page.locator("#patient-duplicate-warning")
        expect(warning).to_contain_text(name)
        override = warning.get_by_role("button", name=gettext("Register anyway"))
        assert _registrations(intake_staff, key) == 0
        if not scripts:
            with expect_document(page):
                field.press("Enter")
            assert _registrations(intake_staff, key) == 0
            expect(warning).to_contain_text(name)
            field.fill(f"{name} Editada")
            click_to_navigate(override)

        # With HTMX only the final, explicit confirmation navigates.
        with expect_document(page):
            if scripts:
                with page.expect_response(url):
                    field.press("Enter")
                assert _registrations(intake_staff, key) == 0
                wait_for_js(page, SETTLED_JS)
                expect(warning).to_contain_text(name)
                field.fill(f"{name} Editada")
                assert _submit(page, "[name=confirm_duplicate]") == OK
            assert _registrations(intake_staff, key) == 0
            expect(warning).to_contain_text(name)
            override.click()
        expect(page.locator("#intake-registered")).to_be_visible()
        assert _registrations(intake_staff, key) == 1
        _check_warned_edits(page, intake_staff, url, name, scripts=scripts)


def _check_warned_edits(
    page: Page, staff: dict[str, str], url: str, name: str, *, scripts: bool
) -> None:
    field = page.locator("#id_full_name")
    birthday = page.locator("#id_birth_date")
    override = page.locator("[name=confirm_duplicate]")
    for edit in ("clear", "day", "name"):
        goto_settled(page, url)
        field.fill(name)
        birthday.fill("1982-06-11" if scripts else "1982-06-12")
        key = page.locator("input[name=idempotency_key]").input_value()
        if scripts:
            assert _submit(page, REGISTER) == OK
        else:
            click_to_navigate(page.locator(REGISTER))
        expect(page.locator("#patient-duplicate-warning")).to_contain_text(name)
        if edit == "clear":
            birthday.fill("")
        elif edit == "day":
            birthday.fill("1982-06-12" if scripts else "1982-06-13")
        else:
            field.fill(f"{uuid4().hex[:6]} Corrigida")
        if not scripts:
            with expect_document(page):
                if edit == "day":
                    override.click()
                else:
                    field.press("Enter")
        with expect_document(page):
            if scripts:
                with page.expect_response(url):
                    if edit == "day":
                        override.click()
                    else:
                        field.press("Enter")
                wait_for_js(page, SETTLED_JS)
            assert _registrations(staff, key) == 0
            expect(page.locator("#patient-registration-review")).to_have_text(
                gettext("Check the changed details before registering.")
            )
            expect(override).to_have_count(0)
            field.press("Enter")
        expect(page.locator("#intake-registered")).to_be_visible()
        assert _registrations(staff, key) == 1


def test_native_post_completes_find_and_register_without_javascript(
    intake_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    intake_staff: dict[str, str],
) -> None:
    context: BrowserContext = intake_browser.new_context(
        locale="pt-BR",
        viewport={"width": 768, "height": 1024},
        java_script_enabled=False,
    )
    page = context.new_page()
    page.set_default_timeout(20_000)
    patients = f"/intake/clinics/{intake_staff['clinic_a']}/patients/"
    native = f"Nádia Sintética {uuid4().hex[:4]}"
    number = cpf(uuid4().int % 10**9)
    try:
        _sign_in(page, renewal_base_url, intake_staff)
        goto_settled(page, f"{renewal_base_url}{patients}new/")
        page.locator("#id_full_name").fill(native)
        page.locator("#id_birth_date").fill("1984-09-09")
        page.locator("#id_identifier_value").fill(number)
        click_to_navigate(page.locator(REGISTER))
        page.wait_for_url(f"**{patients}")
        expect(page.locator("#intake-registered")).to_be_visible()
        page.locator("#id_q").fill(native)
        click_to_navigate(page.locator(SEARCH))
        assert page.url == f"{renewal_base_url}{patients}"
        assert _row_names(page) == [native]
        # Without scripts the browser owns the focus move: the status is the
        # document's only autofocus candidate and is programmatically focusable.
        _assert_autofocus_target(page, "patient-results-status")
        # WebKit may apply it only after load; the next fill must not race it.
        await_autofocus(page.locator(STATUS))
        assert _no_overflow(page)
        _capture(page, renewal_artifact_root, "native-results-768", full_page=False)

        # Native validation error: the summary is the focus target, the input kept.
        _remove_attribute(page, "#id_q", "minlength")
        page.locator("#id_q").fill("N")
        click_to_navigate(page.locator(SEARCH))
        _assert_autofocus_target(page, "intake-errors")
        expect(page.locator("#id_q")).to_have_value("N")
        expect(page.locator("#id_q")).to_have_attribute(
            "aria-describedby", "patient-search-help id_q_error"
        )
        _capture(page, renewal_artifact_root, "native-invalid-768", full_page=False)

        # By CPF: the browser itself opens both lists, and the search keeps its part
        # open. Another action of the row and the booking are one press further.
        for action, title in (
            (gettext("Contacts"), gettext("Contacts and messaging preferences")),
            (gettext("Book appointment"), gettext("Book an appointment")),
        ):
            goto_settled(page, f"{renewal_base_url}{patients}")
            _open_document_search(page)
            page.locator("#id_identifier_kind").select_option("cpf")
            page.locator("#id_identifier_value").fill(number)
            click_to_navigate(page.locator(SEARCH))
            assert page.url == f"{renewal_base_url}{patients}"
            expect(page.locator("#id_identifier_value")).to_have_value(number)
            expect(page.locator("#id_identifier_value")).to_be_visible()
            assert _row_names(page) == [native]
            if action != gettext("Book appointment"):
                page.locator(f"{ROWS} summary").click()
            click_to_navigate(page.locator(f"{ROWS} button", has_text=action))
            expect(page.locator("h1")).to_have_text(title)
        expect(page.locator("#booking-patient")).to_have_text(native)
    finally:
        context.close()


# --------------------------------------------------------------------------
# Failure journey steps
# --------------------------------------------------------------------------


def _empty_and_invalid_search(page: Page, patients: str, root: Path) -> None:
    width = _width(page)
    status = page.locator(STATUS)
    _search(page, "Zeferino")
    expect(status).to_have_text(
        gettext("No patient named \u201c%(term)s\u201d in this clinic.")
        % {"term": "Zeferino"}
    )
    assert _focused(page) == "patient-results-status"
    registration = page.locator(".intake-empty form")
    expect(registration).to_have_attribute("action", f"{patients}new/")
    expect(registration).to_have_attribute("method", "post")
    expect(registration.locator("[name=prefill_name]")).to_have_value("Zeferino")
    expect(page.locator(".intake-table")).to_have_count(0)
    assert _no_overflow(page)
    _capture(page, root, f"search-empty-{width}")

    # Invalid search data over HTMX: the alert names the field and the fix,
    # the typed value stays in the input.
    _remove_attribute(page, "#id_q", "minlength")
    _search(page, "Z")
    alert = page.locator(ALERT)
    expect(alert).to_have_attribute("role", "alert")
    expect(alert).to_contain_text(gettext("We could not run that search"))
    expect(alert).to_contain_text(gettext("Patient name"))
    assert _focused(page) == "intake-errors"
    expect(page.locator("#id_q")).to_have_value("Z")
    assert _no_overflow(page)
    _capture(page, root, f"search-invalid-{width}")
    alert.get_by_role("link").click()
    assert _focused(page) == "id_q"

    # A name beside a document number: the conflict does not hide the way to
    # the document type that is missing.
    _open_document_search(page)
    page.locator("#id_identifier_value").fill("123")
    _search(page, "Ana")
    expect(alert).to_contain_text(gettext("Search by name or by document, not both."))
    assert_summary_leads_on(
        page, ["id_identifier_kind"], page.locator(".site-footer a").first
    )
    alert.get_by_role("link").click()
    assert _focused(page) == "id_identifier_kind"
    expect(page.locator("#id_identifier_kind_error")).to_be_visible()
    assert _no_overflow(page)
    _capture(page, root, f"search-conflict-{width}")

    # The next search takes the error away and leaves the part as staff have it.
    page.locator("#id_identifier_value").fill("")
    _search(page, "Zeferino")
    expect(page.locator("#id_identifier_value")).to_be_visible()
    expect(page.locator(".field-error, .field--error, [aria-invalid]")).to_have_count(0)


def _register_long_double_name(page: Page, base_url: str, patients: str) -> str:
    """Register a person with a long name and a legal name, and return the name."""
    mark = uuid4().hex[:4]
    social = f"Olívia Aparecida Conceição dos Santos Ferreira {mark}"
    goto_settled(page, f"{base_url}{patients}new/")
    page.locator("#id_full_name").fill(f"Otávio dos Santos Sintético {mark}")
    page.locator("#id_social_name").fill(social)
    page.locator("#id_birth_date").fill("1984-09-02")
    with expect_document(page):
        page.locator(REGISTER).click()
    page.wait_for_url(f"**{patients}")
    return social


def _long_name(page: Page, base_url: str, patients: str, root: Path) -> None:
    """An 80-character name stays whole at this width; nothing scrolls sideways.

    Under the shell's bars a wider substitute font gives a long name more lines. Its
    row still ends above the bottom bar after the search, down to its last line, and
    so does the row of a long name with a legal name where the window is low.
    """
    _search(page, "Albuquerque")
    assert _row_names(page) == [LONG_NAME]
    expect(page.locator(".intake-table tbody th")).to_have_text(LONG_NAME)
    assert _no_overflow(page)
    width = _width(page)
    _capture(page, root, f"search-long-name-{width}")
    if width not in BAR_WINDOWS:
        return
    queries = ["Albuquerque"]
    if width >= TABLE_FROM:
        # Where a row is one line of the table, a second name fits the room too.
        queries.append(_register_long_double_name(page, base_url, patients))
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": width, "height": BAR_WINDOWS[width]},
        service_workers="block",
        storage_state=page.context.storage_state(),
    )
    try:
        plain = context.new_page()
        plain.set_default_timeout(20_000)
        plain.route(re.compile(r"\.woff2"), lambda route: route.abort())
        for query in queries:
            goto_settled(plain, f"{base_url}{patients}")
            assert "loaded" not in evaluate_js(plain, FONTS_JS)
            _search(plain, query)
            _assert_row_seen(plain.locator(ROWS))
    finally:
        context.close()


def _empty_registration(page: Page, base_url: str, patients: str) -> None:
    """Nothing typed: the summary takes the focus and leads to the first field.

    So does the next refusal, after its link was followed.
    """
    goto_settled(page, f"{base_url}{patients}new/")
    first, missing = page.locator("#id_full_name"), "id_full_name"
    needed = "Enter the legal name or the social name."
    assert gettext(needed) != needed
    assert _submit(page, REGISTER) == OK
    expect(page.locator(ALERT)).to_contain_text(gettext(needed))
    assert_summary_leads_on(page, [missing], first)
    assert_links_reach_fields(page, [missing])
    assert _submit(page, REGISTER) == OK
    assert_summary_leads_on(page, [missing], first)


def _invalid_registration(page: Page, base_url: str, patients: str, root: Path) -> None:
    goto_settled(page, f"{base_url}{patients}new/")
    page.locator("#id_full_name").fill("Teste Sintético Futuro")
    page.locator("#id_birth_date").fill("3999-01-01")
    assert _submit(page, REGISTER) == OK
    alert = page.locator(ALERT)
    expect(alert).to_contain_text(gettext("We could not register that patient"))
    expect(alert).to_contain_text(
        gettext("Enter a patient name and a valid birth date.")
    )
    assert _focused(page) == "intake-errors"
    expect(page.locator("#id_full_name")).to_have_value("Teste Sintético Futuro")
    expect(page.locator("#id_birth_date")).to_have_value("3999-01-01")
    assert _no_overflow(page)
    _capture(page, root, f"register-invalid-{_width(page)}")
    _remove_attribute(page, "#id_full_name", "required")
    page.locator("#id_full_name").fill("   ")
    page.locator("#id_birth_date").fill("1990-01-01")
    assert _submit(page, REGISTER) == OK
    expect(page.locator("#id_full_name")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#id_full_name_error")).to_be_visible()
    assert _focused(page) == "intake-errors"
    alert.get_by_role("link").click()
    assert _focused(page) == "id_full_name"


def _duplicate_registration(
    page: Page, base_url: str, patients: str, root: Path
) -> None:
    """One key with the same data registers once; other data is refused."""
    key = page.locator("input[name=idempotency_key]").get_attribute("value")
    assert key
    # Each width registers on this day, so no name word may repeat between them.
    duplicate = f"Dupla{_width(page)} {uuid4().hex[:8]}"
    payload: dict[str, str | float | bool] = {
        "csrfmiddlewaretoken": _csrf(page),
        "full_name": duplicate,
        "birth_date": "1991-06-07",
        "idempotency_key": key,
    }
    replays = [
        page.request.post(
            f"{base_url}{patients}new/",
            form=payload,
            headers={"Referer": f"{base_url}{patients}new/"},
            max_redirects=0,
        )
        for _ in range(2)
    ]
    assert [reply.status for reply in replays] == [SEE_OTHER, SEE_OTHER]
    assert all(reply.headers["location"] == patients for reply in replays)
    page.locator("#id_full_name").fill(f"{duplicate} Alterada")
    page.locator("#id_birth_date").fill("1991-06-07")
    assert _submit(page, REGISTER) == OK
    expect(page.locator(ALERT)).to_contain_text(
        gettext("This registration was already submitted differently.")
    )
    expect(page.locator("#id_full_name")).to_have_value(f"{duplicate} Alterada")
    assert _no_overflow(page)
    _capture(page, root, f"register-duplicate-{_width(page)}")
    goto_settled(page, f"{base_url}{patients}")
    _search(page, duplicate)
    assert _row_names(page) == [duplicate]


def _foreign_clinic(
    page: Page, base_url: str, clinic_b: str, patients_a: str, root: Path
) -> None:
    """No role in clinic B: its registry is refused on GET and POST, never named."""
    patients_b = f"/intake/clinics/{clinic_b}/patients/"
    response = goto_settled(page, f"{base_url}{patients_b}")
    assert response is not None
    assert response.status == NOT_FOUND
    expect(page.locator("h1")).to_have_text(gettext("Page unavailable"))
    expect(page.locator(".nav-clinic")).to_contain_text(CLINIC_A)
    body = page.content()
    assert CLINIC_B not in body
    assert FOREIGN_NAME not in body
    assert _no_overflow(page)
    _capture(page, root, f"foreign-clinic-denied-{_width(page)}")
    goto_settled(page, f"{base_url}{patients_a}")
    refused = page.request.post(
        f"{base_url}{patients_b}",
        form={"csrfmiddlewaretoken": _csrf(page), "q": "Marina", "page": "1"},
        headers={"Referer": f"{base_url}{patients_a}"},
    )
    assert refused.status == NOT_FOUND
    assert FOREIGN_NAME not in refused.text()
    # The same name searched in clinic A never surfaces clinic B's patient.
    _search(page, "Estrangeira")
    expect(page.locator(".intake-table")).to_have_count(0)
    assert FOREIGN_NAME not in page.content()


def test_failures_preserve_input_and_never_cross_the_clinic_scope(
    journey: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    intake_staff: dict[str, str],
    browser_report: dict[str, object],
) -> None:
    page = journey
    width = _width(page)
    errors = _watch_errors(page)
    root = renewal_artifact_root
    patients_a = f"/intake/clinics/{intake_staff['clinic_a']}/patients/"
    _sign_in(page, renewal_base_url, intake_staff)
    goto_settled(page, f"{renewal_base_url}{patients_a}")
    _empty_and_invalid_search(page, patients_a, root)
    _long_name(page, renewal_base_url, patients_a, root)
    _empty_registration(page, renewal_base_url, patients_a)
    _invalid_registration(page, renewal_base_url, patients_a, root)
    _duplicate_registration(page, renewal_base_url, patients_a, root)
    _foreign_clinic(page, renewal_base_url, intake_staff["clinic_b"], patients_a, root)
    # The only console entry is the refused clinic-B document itself (where
    # the engine logs failed responses at all).
    assert_only_refused_document_logged(page, errors, "404")
    checks = browser_report["checks"]
    assert isinstance(checks, list)
    checks.append(
        {
            "surface": "staff-intake",
            "width": width,
            "assertion": "empty result, invalid search, search conflict, long name,"
            " empty, invalid and duplicate registration, foreign clinic denied; no"
            " horizontal overflow in any of these states",
            "console_errors": errors,
        }
    )


@pytest.mark.parametrize("form", ["search", "register"])
def test_a_request_that_never_arrives_says_so_and_keeps_what_was_typed(
    intake_browser: Browser,
    renewal_base_url: str,
    intake_staff: dict[str, str],
    form: str,
) -> None:
    """Without a word, the last patient's row would stand under the new name."""
    context = intake_browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        service_workers="block",
    )
    page = context.new_page()
    page.set_default_timeout(20_000)
    patients = f"/intake/clinics/{intake_staff['clinic_a']}/patients/"
    path = patients if form == "search" else f"{patients}new/"
    field = page.locator("#id_q" if form == "search" else "#id_full_name")
    selector, submit = FORMS[form]
    notice = page.locator(f"{selector} [data-network-error]")
    try:
        _sign_in(page, renewal_base_url, intake_staff)
        goto_settled(page, f"{renewal_base_url}{path}")
        if form == "search":
            _search(page, "Marina Sintética P001")
        expect(notice).to_be_hidden()
        field.fill("Marina Sintética P002")
        page.route(f"**{path}", lambda route: route.abort())
        page.locator(submit).click()
        expect(notice).to_be_focused()
        assert_seen(notice)
        expect(field).to_have_value("Marina Sintética P002")
        expect(page.locator(submit)).to_be_enabled()
        page.unroute(f"**{path}")
        if form == "search":
            assert _row_names(page) == ["Marina Sintética P001"]
            _submit(page, submit)
            assert _row_names(page) == ["Marina Sintética P002"]
            expect(notice).to_be_hidden()
    finally:
        context.close()


def test_recovered_override_rechecks_the_duplicate_without_saving(
    renewal_page: Page, renewal_base_url: str, intake_staff: dict[str, str]
) -> None:
    page, base, staff = renewal_page, renewal_base_url, intake_staff
    url = f"{base}/intake/clinics/{staff['clinic_a']}/patients/new/"
    _sign_in(page, base, staff)
    goto_settled(page, url)
    # The bulk search fixture has no duplicate-hint rows. A real first
    # registration writes the same lookup index the second POST will query.
    # Nobody in the fixture has this birthday, so only the second POST asks.
    name = f"{uuid4().hex[:8]} Pessoa Sintética"
    birth = "1975-06-16"
    page.locator("#id_full_name").fill(name)
    page.locator("#id_birth_date").fill(birth)
    click_to_navigate(page.locator(REGISTER))
    expect(page.locator("#intake-registered")).to_be_visible()
    goto_settled(page, url)
    key = page.locator("[name=idempotency_key]").input_value()
    values = {
        "full_name": name,
        "birth_date": birth,
        "social_name": "Nome social sintético",
        "identifier_value": "SINT-RECUP-36",
    }
    page.locator("#id_identifier_kind").select_option("other")
    for name, text in values.items():
        page.locator(f"#id_{name}").fill(text)
    assert _submit(page, REGISTER) == OK
    warning = page.locator("#patient-duplicate-warning")
    expect(warning).to_contain_text(values["full_name"])
    assert _registrations(staff, key) == 0

    other = page.context.new_page()
    try:
        goto_settled(other, base + "/auth/logout/")
        click_to_navigate(other.locator("form button[type=submit]"))
        warning.get_by_role("button", name=gettext("Register anyway")).click()
        expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
        copies = page.get_by_role("textbox")
        expect(copies).to_have_count(len(values) + 1)
        assert {box.input_value() for box in copies.all()} == {
            *values.values(),
            gettext("Other document"),
        }
        assert _registrations(staff, key) == 0
        _sign_in(other, base, staff)
        with page.expect_response(
            lambda r: r.url == url and r.request.method == "POST"
        ):
            page.get_by_role("button", name="Tentar de novo").click()
        expect(warning).to_contain_text(values["full_name"])
        expect(page.locator("#id_identifier_kind")).to_have_value("other")
        for name, text in values.items():
            expect(page.locator(f"#id_{name}")).to_have_value(text)
        assert _registrations(staff, key) == 0
        with expect_document(page):
            with page.expect_response(url):
                page.locator("#id_full_name").press("Enter")
            wait_for_js(page, SETTLED_JS)
            expect(warning).to_be_visible()
            assert _registrations(staff, key) == 0
            leaving = _allow_leaving_registration(page)
            page.get_by_role("link", name=gettext("Back to patient search")).click()
        assert leaving == ["beforeunload"]
        assert _registrations(staff, key) == 0
    finally:
        other.close()


def test_keep_text_registration(
    renewal_page: Page, renewal_base_url: str, intake_staff: dict[str, str]
) -> None:
    page, base, staff = renewal_page, renewal_base_url, intake_staff
    _sign_in(page, base, staff)
    patients = f"{base}/intake/clinics/{staff['clinic_a']}/patients/"
    goto_settled(page, patients + "new/")
    name = f"Cadastro Sintético Recuperado {uuid4().hex[:8]}"
    key = page.locator("[name=idempotency_key]").input_value()

    def registrations() -> int:
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant',%s,true)",
                [staff["organization"]],
            )
            row = conn.execute(
                "SELECT count(*) FROM clinic_app.intake_patientclinicenrollment "
                "WHERE clinic_id=%s AND idempotency_key=%s",
                [staff["clinic_a"], key],
            ).fetchone()
            assert row is not None
            return int(row[0])

    page.locator("#id_full_name").fill(name)
    page.locator("#id_birth_date").fill("3999-01-01")
    assert _submit(page, REGISTER) == OK
    expect(page.locator(ALERT)).to_be_visible()
    page.locator("#id_birth_date").fill("1990-05-17")
    other = page.context.new_page()
    goto_settled(other, base + "/auth/logout/")
    click_to_navigate(other.locator("form button[type=submit]"))
    page.locator(REGISTER).click()
    expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
    assert registrations() == 0
    copies = page.get_by_role("textbox")
    expect(copies).to_have_count(2)
    expect(copies.first).to_have_value(name)
    expect(copies.last).to_have_value("1990-05-17")
    expect(page.locator(".nav, input")).to_have_count(0)
    _sign_in(other, base, staff)
    click_to_navigate(page.get_by_role("button", name="Tentar de novo"))
    expect(page).to_have_url(patients)
    assert registrations() == 1
    _search(page, name)
    assert _row_names(page) == [name]


# What htmx writes for each request that it cancels.
CANCELLED_LOG = [
    f"htmx:{event}, [object HTMLDivElement]" for event in ("afterRequest", "sendAbort")
]
WRONG_NUMBER = "52998224724"
SAME_INPUTS_JS = """
(inputs) => inputs.every((input) => input === document.getElementById(input.id))
"""


class _Overlap:
    """Hold the first search or page request while a person goes on with the page."""

    def __init__(self, page: Page, patients: str) -> None:
        self.page = page
        self.held: list[Route] = []
        self.sent: list[Request] = []
        self.failed: list[Request] = []
        page.on("requestfailed", self._fail)
        page.route(f"**{patients}", self._route)

    def _fail(self, request: Request) -> None:
        self.failed.append(request)

    def _route(self, route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        self.sent.append(route.request)
        if self.held:
            route.continue_()
        else:
            self.held.append(route)

    def start(self, control: str) -> None:
        with self.page.expect_request(lambda request: request.method == "POST"):
            self.page.locator(control).click()

    def let_the_first_answer_arrive(self) -> None:
        """Also what a page without the cancellation would show then."""
        (first,) = self.held
        if first.request not in self.failed:
            with self.page.expect_request_finished(
                lambda request: request == first.request
            ):
                first.continue_()
        wait_for_js(self.page, SETTLED_JS)

    def assert_first_was_cancelled(self) -> None:
        assert self.failed == [self.sent[0]]
        assert len(self.sent) == 2
        expect(self.page.locator(SEARCH)).to_be_enabled()
        expect(self.page.locator("[data-network-error]")).to_be_hidden()


@contextlib.contextmanager
def _overlapping(
    browser: Browser, base_url: str, staff: dict[str, str]
) -> Iterator[tuple[Page, _Overlap]]:
    """Two pages of matches on the screen, and a watch on what follows."""
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        service_workers="block",
    )
    page = context.new_page()
    page.set_default_timeout(20_000)
    patients = f"/intake/clinics/{staff['clinic_a']}/patients/"
    try:
        _sign_in(page, base_url, staff)
        goto_settled(page, f"{base_url}{patients}")
        errors = _watch_errors(page)
        _search(page, "Marina Sint")
        _open_document_search(page)
        inputs = page.evaluate_handle(
            "() => ['id_identifier_kind', 'id_identifier_value']"
            ".map((id) => document.getElementById(id))"
        )
        both = _Overlap(page, patients)
        yield page, both
        assert inputs.evaluate(SAME_INPUTS_JS)
        assert WRONG_NUMBER not in str(evaluate_js(page, MARKUP_JS))
        # Every test here cancels one request on purpose, the first.
        assert both.failed == [both.sent[0]]
        assert sorted(errors) == CANCELLED_LOG
    finally:
        context.close()


NEXT_PAGE = ".intake-pagination button"


def _start_wrong_document_search(page: Page, start: Callable[[str], None]) -> None:
    page.locator("#id_q").fill("")
    page.locator("#id_identifier_kind").select_option("cpf")
    page.locator("#id_identifier_value").fill(WRONG_NUMBER)
    start(SEARCH)


def _assert_second_page(page: Page) -> None:
    where = gettext("Page %(page)s of %(pages)s.") % {"page": 2, "pages": 2}
    expect(page.locator(STATUS)).to_contain_text(where)


def test_a_late_refusal_leaves_the_page_that_followed_it_alone(
    intake_browser: Browser, renewal_base_url: str, intake_staff: dict[str, str]
) -> None:
    """Staff give up a slow document search and turn to the next page of names."""
    with _overlapping(intake_browser, renewal_base_url, intake_staff) as (page, both):
        value = page.locator("#id_identifier_value")
        _start_wrong_document_search(page, both.start)
        page.locator("#id_identifier_kind").select_option("")
        value.fill("")
        page.locator(f"{DOCUMENT} > summary").click()
        page.locator("#id_q").fill("Marina Sint")
        page.locator(NEXT_PAGE).click()
        _assert_second_page(page)
        rows = _row_names(page)
        both.let_the_first_answer_arrive()

        _assert_second_page(page)
        assert _row_names(page) == rows
        expect(value).to_be_hidden()
        expect(value).to_have_value("")
        expect(page.locator(".field-error, .field--error")).to_have_count(0)
        expect(page.locator(ALERT)).to_have_count(0)
        assert _focused(page) == "patient-results-status"
        both.assert_first_was_cancelled()


def test_a_late_page_leaves_the_refusal_that_followed_it_alone(
    intake_browser: Browser, renewal_base_url: str, intake_staff: dict[str, str]
) -> None:
    with _overlapping(intake_browser, renewal_base_url, intake_staff) as (page, both):
        both.start(NEXT_PAGE)
        _start_wrong_document_search(page, lambda search: page.locator(search).click())
        expect(page.locator(ALERT)).to_be_focused()
        both.let_the_first_answer_arrive()

        expect(page.locator(ALERT)).to_have_count(1)
        assert_summary_leads_on(
            page, ["id_identifier_value"], page.locator(".site-footer a").first
        )
        assert_links_reach_fields(page, ["id_identifier_value"])
        expect(page.locator("#id_identifier_value_error")).to_be_visible()
        expect(page.locator("#id_identifier_value")).to_have_value(WRONG_NUMBER)
        expect(page.locator(ROWS)).to_have_count(0)
        both.assert_first_was_cancelled()


def test_pressing_twice_gives_one_result(
    intake_browser: Browser, renewal_base_url: str, intake_staff: dict[str, str]
) -> None:
    """The second press of a page link counts; a search cannot be sent twice."""
    with _overlapping(intake_browser, renewal_base_url, intake_staff) as (page, both):
        both.start(NEXT_PAGE)
        page.locator(NEXT_PAGE).click()
        _assert_second_page(page)
        both.let_the_first_answer_arrive()
        _assert_second_page(page)
        expect(page.locator(STATUS)).to_have_count(1)
        both.assert_first_was_cancelled()

        page.locator("#id_q").fill("Marina Sintética P001")
        with page.expect_response(lambda answer: answer.request.method == "POST"):
            page.locator(SEARCH).dblclick()
        wait_for_js(page, SETTLED_JS)
        assert _row_names(page) == ["Marina Sintética P001"]
        assert len(both.sent) == 3


# --------------------------------------------------------------------------
# Reflow and preferences
# --------------------------------------------------------------------------


def _assert_rows_hold(page: Page) -> list[tuple[str, int]]:
    """Name and birth date are whole and in sight, and no part of a row is cut.

    Return the words that had to break, with the letters on their shortest line.
    """
    assert _no_overflow(page)
    region = page.locator(".table-scroll")
    assert evaluate_js(region, "(box) => box.scrollWidth <= box.clientWidth")
    for row in page.locator(ROWS).all()[:3]:
        # The whole row, clear of the phone's bars: the date stands under the name.
        evaluate_js(row, "(row) => row.scrollIntoView({behavior: 'instant'})")
        assert_seen(row.locator("th, td[data-label]"))
    parts = page.locator(ROWS).locator("th, td[data-label]")
    return [
        (word, letters) for word, letters in evaluate_all_js(parts, BROKEN_WORDS_JS)
    ]


def _assert_names_hold_in_little_room(page: Page) -> None:
    """No broken word when zoomed, with doubled text, at 320px and at 768px."""
    for query in ("Marina Sintética", "Albuquerque", "Wolfeschlegel"):
        page.set_viewport_size({"width": 1280, "height": 900})
        evaluate_js(page, ENLARGE_JS, {})
        _search(page, query)
        for size, style in LITTLE_ROOM:
            page.set_viewport_size(size)
            evaluate_js(page, ENLARGE_JS, style)
            broken = _assert_rows_hold(page)
            if query == "Wolfeschlegel":  # 35 letters: longer than any line here
                assert all(letters >= MIN_LETTERS for _, letters in broken), broken
            else:
                assert broken == [], (size, style)
            page.locator(f"{ROWS} summary").first.click()
            assert _no_overflow(page), (size, style)
            assert evaluate_js(
                page.locator(".table-scroll"),
                "(box) => box.scrollWidth <= box.clientWidth",
            ), (size, style)
            page.locator(f"{ROWS} summary").first.click()
    evaluate_js(page, ENLARGE_JS, {})


def _assert_row_layout(page: Page, width: int) -> None:
    """One line with room for it; else the birth date under the name, at one edge."""
    name, born, action, more = evaluate_js(page.locator(ROWS).first, ROW_BOXES_JS)
    if width >= TABLE_FROM:
        assert name["left"] < born["left"] < action["left"] < more["left"], width
        assert max(part["top"] for part in (name, born, action, more)) < min(
            part["bottom"] for part in (name, born, action, more)
        ), width
        return
    assert born["left"] == name["left"], width
    assert 0 <= born["top"] - name["bottom"] < LINE_GAP_PX, width
    assert action["left"] >= name["right"], width
    assert (more["left"], more["right"] <= action["right"]) == (action["left"], True)
    assert 0 <= more["top"] - action["bottom"] < LINE_GAP_PX, width


def _reflow(page: Page, root: Path) -> dict[str, object]:
    assert_work_starts(page)
    assert_reflows(page)
    _search(page, "Marina")
    assert_reflows(page)
    displays: dict[int, str] = {}
    heights: dict[int, float] = {}
    for width in WIDTHS:
        page.set_viewport_size({"width": width, "height": 900})
        displays[width] = str(
            page.evaluate(
                "getComputedStyle(document.querySelector('.intake-table tbody tr'))"
                ".display"
            )
        )
        heights[width] = float(
            page.evaluate(
                "document.querySelector('.intake-table tbody button')"
                ".getBoundingClientRect().height"
            )
        )
        assert _no_overflow(page), width
        assert heights[width] >= MIN_TARGET_PX, (width, heights[width])
        _assert_row_layout(page, width)
        _capture(page, root, f"search-results-{width}", full_page=False)
    assert displays[1280] == displays[768] == "table-row"
    assert displays[640] == displays[375] == displays[320] == "grid"

    # Long content at every width, captured at the 320px reflow floor: the
    # whole 80-character name stays readable and an unbreakable surname wraps
    # inside its block instead of scrolling the page.
    _search(page, "Albuquerque")
    assert _row_names(page) == [LONG_NAME]
    for width in WIDTHS:
        page.set_viewport_size({"width": width, "height": 900})
        assert _no_overflow(page), width
        expect(page.locator(".intake-table tbody th")).to_have_text(LONG_NAME)
        page.locator(ROWS).scroll_into_view_if_needed()
        _assert_row_seen(page.locator(ROWS))
    _capture(page, root, "search-long-name-320")
    _search(page, "Wolfeschlegel")
    assert _row_names(page) == [UNBROKEN_NAME]
    assert _no_overflow(page)
    assert_reflows(page)
    _capture(page, root, "search-unbroken-name-320", full_page=False)
    report: dict[str, object] = {
        str(width): {"row_display": displays[width], "button_height": heights[width]}
        for width in WIDTHS
    }
    report["long_name_widths_without_overflow"] = list(WIDTHS)
    _assert_names_hold_in_little_room(page)
    page.set_viewport_size({"width": 1280, "height": 900})
    click_to_navigate(page.locator(REGISTER_LINK))
    assert_work_starts(page)
    assert_reflows(page)
    title, panel = (
        page.locator(part).bounding_box() for part in ("h1", "#patient-create-panel")
    )
    assert title is not None
    assert panel is not None
    assert panel["x"] == title["x"]
    assert panel["width"] <= FORM_MAX_PX
    return report


def _forced_colors(page: Page, root: Path) -> dict[str, object]:
    assert page.evaluate("matchMedia('(forced-colors: active)').matches")
    _search(page, "Zeferino")
    empty_border = page.evaluate(
        "getComputedStyle(document.querySelector('.intake-empty')).borderTopStyle"
    )
    assert empty_border == "dashed"
    _search(page, "Marina")
    row_border = page.evaluate(
        "getComputedStyle(document.querySelector('.intake-table tbody tr th'))"
        ".borderBottomStyle"
    )
    assert row_border == "solid"
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    ring = _ring(page)
    assert ring["style"] == "solid"
    _capture(page, root, "search-results-forced-colors-1280", full_page=False)
    return {"empty_border": empty_border, "row_border": row_border, "ring": ring}


def _zoom_200(
    page: Page, base_url: str, patients: str, root: Path
) -> dict[str, object]:
    """A 1280px window at 200% browser zoom: 640 CSS px at device pixel ratio 2.

    Chromium implements page zoom as a device-scale change, so the context's
    ``device_scale_factor`` and halved viewport are the zoomed window itself;
    every capture here is 1280 device pixels wide with 200%-size text.
    """
    metrics = dict(
        page.evaluate(
            "({device_pixel_ratio: devicePixelRatio, css_viewport_width: innerWidth,"
            " root_font_size: getComputedStyle(document.documentElement).fontSize})"
        )
    )
    assert metrics["device_pixel_ratio"] == ZOOM_FACTOR, metrics
    assert metrics["css_viewport_width"] == ZOOM_WINDOW // ZOOM_FACTOR, metrics
    assert _no_overflow(page)
    captures = [_capture(page, root, "search-blank-zoom-200")]
    _search(page, "Albuquerque")
    expect(page.locator(".intake-table tbody th")).to_have_text(LONG_NAME)
    assert _no_overflow(page)
    row_display = str(
        page.evaluate(
            "getComputedStyle(document.querySelector('.intake-table tbody tr')).display"
        )
    )
    assert row_display == "grid"
    height = float(
        page.evaluate(
            "document.querySelector('.intake-table tbody button')"
            ".getBoundingClientRect().height"
        )
    )
    assert height >= MIN_TARGET_PX, height
    captures.append(_capture(page, root, "search-results-zoom-200"))
    goto_settled(page, f"{base_url}{patients}new/")
    page.locator("#id_full_name").fill("Teste Sintético Ampliado")
    page.locator("#id_birth_date").fill("3999-01-01")
    assert _submit(page, REGISTER) == OK
    expect(page.locator(ALERT)).to_be_visible()
    assert _focused(page) == "intake-errors"
    assert _no_overflow(page)
    captures.append(_capture(page, root, "register-invalid-zoom-200"))
    return {
        **metrics,
        "window_width": ZOOM_WINDOW,
        "row_display": row_display,
        "button_height": height,
        "captures": captures,
    }


def test_reflow_forced_colors_reduced_motion_and_zoom_keep_the_registry_usable(
    intake_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    intake_staff: dict[str, str],
) -> None:
    root = renewal_artifact_root
    patients = f"/intake/clinics/{intake_staff['clinic_a']}/patients/"
    report: dict[str, object] = {}
    scenes: list[tuple[str, dict[str, Any]]] = [
        ("widths", {"viewport": {"width": 1280, "height": 900}}),
        (
            "forced_colors",
            {"viewport": {"width": 1280, "height": 900}, "forced_colors": "active"},
        ),
        (
            "reduced_motion",
            {"viewport": {"width": 375, "height": 900}, "reduced_motion": "reduce"},
        ),
        (
            "zoom_200",
            {
                "viewport": {
                    "width": ZOOM_WINDOW // ZOOM_FACTOR,
                    "height": 900 // ZOOM_FACTOR,
                },
                "device_scale_factor": ZOOM_FACTOR,
            },
        ),
    ]
    for scene, options in scenes:
        context = new_context(intake_browser, locale="pt-BR", **options)
        page = context.new_page()
        page.set_default_timeout(20_000)
        try:
            _sign_in(page, renewal_base_url, intake_staff)
            goto_settled(page, f"{renewal_base_url}{patients}")
            if scene == "widths":
                report[scene] = _reflow(page, root)
            elif scene == "forced_colors":
                report[scene] = _forced_colors(page, root)
            elif scene == "zoom_200":
                report[scene] = _zoom_200(page, renewal_base_url, patients, root)
            else:
                transition = page.evaluate(
                    "getComputedStyle(document.querySelector("
                    "'#patient-search-form button')).transitionDuration"
                )
                assert transition == "0s"
                report[scene] = {"button_transition": transition}
        finally:
            context.close()
    destination = root / "staff-intake" / "accessibility-report.json"
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    destination.chmod(0o600)
