"""Real-browser IA shell (todo 13): role matrix, command palette, patient banner.

Part of the ``workspace`` suite. Owner access only seeds synthetic staff and
patients; the product runs as ``clinic_app``. Every wait subscribes to a
navigation, response or dialog state, never a timer.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

import psycopg
import pytest
from apps.intake.patient_name_index import PURPOSE, normalized_name_bytes
from django.contrib.auth.hashers import make_password
from django.utils.translation import gettext
from django_otp.oath import TOTP
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from renewal.browser._fixture_secrets import fixture_dsn, new_password, new_totp_key
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    track_background_refreshes,
    wait_for_signed_in,
)
from renewal.browser._page_wait import (
    WaitTimeoutError,
    await_autofocus,
    evaluate_all_js,
    evaluate_js,
    wait_for_js,
)
from renewal.browser._protected import encrypt, kek
from renewal.browser._totp_devices import reset_totp_device, seed_totp_device
from renewal.browser.engines import focus_reveal, full_page_screenshot
from renewal.browser.test_availability import _sign_in_physician, availability_staff
from renewal.browser.test_encounter import press
from renewal.browser.test_encounter import seed as seed_encounter

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from playwright.sync_api import Browser, Error, Locator, Page, Response, Route

__all__ = ("availability_staff",)

PATIENT_BASE: Final = "Helena Navegação Sintética"
FOREIGN_BASE: Final = "Otávio Vizinho Sintético"
CLINIC_B: Final = "Clínica Sintética Navegação B"
WIDTHS: Final = (1280, 375, 320)
ROLE_WIDTHS: Final = (1280, 1024, 768, 375, 320)
MIN_TARGET_PX: Final = 44
PINNED_FROM_PX: Final = 768
# From 64rem the navigation is a rail on the left; below it the list wraps on top.
RAIL_FROM_PX: Final = 1024
MAX_TITLE_TOP_PX: Final = 112
# With a six-letter suffix this is a 60-character clinic name.
LONG_CLINIC: Final = "Centro Sintético de Especialidades e Exames da Região"
OK: Final = 200
FORBIDDEN: Final = 403
NOT_FOUND: Final = 404
ENCOUNTER_DAY: Final = "2035-07-03"
AXE_URL: Final = "/static/vendor/axe/axe.min.js"
PRIVILEGED: Final = frozenset(
    {"physician", "clinic_admin", "owner", "clinic_manager", "org_admin"}
)
# Plan annex IA x RP bundles v1 x the route guards the destinations lead to.
# Automations is the RP row "admin" (clinic manager/admin) and "org" (owner).
# Task 79: every role resolves its clinic from its own grants, so finance and the
# org admin get their delivered places and the palette right after sign-in.
EXPECTED: Final = {
    "owner": [
        "agenda",
        "patients",
        "finance",
        "operations",
        "automations",
        "reports",
        "settings",
    ],
    "clinic_admin": [
        "agenda",
        "patients",
        "inbox",
        "messages",
        "finance",
        "operations",
        "automations",
        "reports",
        "settings",
    ],
    "receptionist": [
        "today",
        "agenda",
        "patients",
        "inbox",
        "messages",
        "finance",
        "operations",
        "settings",
    ],
    # Task 53: physicians open Automations > Care coordination for their plans.
    "physician": [
        "today",
        "agenda",
        "patients",
        "inbox",
        "messages",
        "operations",
        "automations",
    ],
    "nurse": ["today", "inbox", "messages"],
    "allied_professional": ["inbox"],
    # Task 56: Finance opens for any holder of a finance-workspace permission:
    # charge.collect (scheduler) or refund/payout.request (clinic manager).
    "scheduler": ["inbox", "messages", "finance", "settings"],
    # Task 50: privacy.requests opens Patients > Data-subject requests.
    "clinic_manager": [
        "patients",
        "inbox",
        "messages",
        "finance",
        "automations",
        "reports",
        "settings",
    ],
    # Task 63: Reports follows charge.read into both bundles.
    "finance": ["finance", "reports"],
    # Task 50: privacy.requests opens Patients > Data-subject requests.
    "org_admin": ["patients", "finance", "automations", "reports", "settings"],
}
# One command each bundle without a clinical landing reaches by name from the
# page shown right after sign-in (tests/core/test_navigation.py TYPED_COMMAND).
TYPED_COMMAND: Final = {
    "finance": ("Reports", "/reports/clinics/{clinic}/"),
    "org_admin": ("Enterprise governance", "/clinics/{clinic}/settings/governance/"),
}
AXE_RUN_JS: Final = """async (include) => {
  const result = await axe.run(include ? {include} : document, {
    runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa',
      'wcag22aa', 'best-practice']},
    resultTypes: ['violations'],
  });
  return result.violations.map((v) => ({
    id: v.id, impact: v.impact, help: v.help,
    nodes: v.nodes.slice(0, 5).map((n) => n.target.join(' ')),
  }));
}"""
# The shell chrome this todo owns, page-wide: skip link, header, section row,
# banner, palette and footer.
TARGETS_JS: Final = """(minimum) => {
  const selector = ['.skip-link', '.site-header a[href]', '.site-header summary',
    '.site-header button', '[data-patient-banner] button',
    '[data-patient-banner] a[href]', '.site-footer a[href]',
    'dialog[open] button', 'dialog[open] input:not([type=hidden])',
    'dialog[open] .combobox-option'].join(',');
  const small = [];
  let checked = 0;
  for (const el of document.querySelectorAll(selector)) {
    if (!el.checkVisibility({visibilityProperty: true})) continue;
    checked += 1;
    const rect = el.getBoundingClientRect();
    if (rect.width < minimum - 0.5 || rect.height < minimum - 0.5) {
      small.push([el.tagName, String(el.className).slice(0, 40),
        Math.round(rect.width), Math.round(rect.height)]);
    }
  }
  return {checked, small};
}"""
# Where the rail, the page beside it and its title sit, from the window's edge.
FRAME_JS: Final = """() => {
  const box = (selector) => {
    const {left, top, right, bottom} = document.querySelector(selector)
      .getBoundingClientRect();
    return {left, top, right, bottom};
  };
  const nav = document.querySelector('.site-header .nav');
  return {rail: box('.site-header'), nav: box('.site-header .nav'),
    main: box('main'), title: box('main h1'), exit: box('.nav-account a'),
    scrolls: nav.scrollHeight > nav.clientHeight,
    sideways: nav.scrollWidth > nav.clientWidth, height: innerHeight};
}"""
# Whether a person can see the focused control, read without changing the page. It is
# painted itself: an opacity of 0, its own or around it, takes clicks but shows nothing.
# Covered are the heights, of three inside the window, where something else is painted
# over it, even what lets clicks through. The edges count its focus ring.
FOCUS_SHOWN_JS: Final = """() => {
  const el = document.activeElement;
  const box = el.getBoundingClientRect();
  const painted = {checkOpacity: true, checkVisibilityCSS: true};
  const through = Array.from(document.body.querySelectorAll('*')).filter((other) =>
    !el.contains(other) && !other.contains(el) && other.checkVisibility(painted)
    && getComputedStyle(other).pointerEvents === 'none'
  ).map((other) => other.getBoundingClientRect());
  const x = box.left + box.width / 2;
  const covered = [0.1, 0.5, 0.9]
    .map((part) => box.top + box.height * part)
    .filter((y) => y >= 0 && y < innerHeight)
    .filter((y) => !el.contains(document.elementFromPoint(x, y))
      || through.some(({left, top, right, bottom}) =>
        left < x && x < right && top < y && y < bottom));
  const {outlineWidth, outlineOffset} = getComputedStyle(el);
  const zoom = box.height / el.offsetHeight;
  const ring = (parseFloat(outlineWidth) + parseFloat(outlineOffset)) * zoom;
  return {control: el.dataset.module || el.className || el.tagName,
    visible: el.checkVisibility(painted), covered,
    top: box.top - ring, bottom: box.bottom + ring, height: innerHeight,
    inside: Math.min(box.bottom, innerHeight) - Math.max(box.top, 0)};
}"""
# The ends of each line of the focused skip link's label that something covers: with
# WCAG 1.4.12 text spacing, then with a label too long for the rail.
COVERED_SKIP_LINK_JS: Final = """() => {
  const link = document.querySelector('.skip-link');
  link.focus();
  return [
    {lineHeight: '1.5', letterSpacing: '0.12em', wordSpacing: '0.16em'},
    {maxWidth: 'none', whiteSpace: 'nowrap'},
  ].flatMap((style) => {
    Object.assign(link.style, style);
    const words = document.createRange();
    words.selectNodeContents(link);
    return Array.from(words.getClientRects()).flatMap((line) =>
      [line.left + 2, line.right - 2]
        .map((x) => document.elementFromPoint(x, line.top + line.height / 2))
        .filter((hit) => !link.contains(hit))
        .map((hit) => [Object.keys(style)[0], hit && hit.className]));
  });
}"""
# The tokens a page is written and drawn with.
PAPER_TOKENS: Final = (
    "--color-ink",
    "--color-primary",
    "--color-surface",
    "--color-surface-raised",
    "--color-surface-sunken",
    "--color-line",
)
TOKENS_JS: Final = """(names) => {
  const style = getComputedStyle(document.documentElement);
  return names.map((name) => style.getPropertyValue(name).trim());
}"""
# Everything the browser keeps for the page: web storage and readable cookies.
STORAGE_JS: Final = """() => ({
  local: Object.fromEntries(Object.entries(localStorage)),
  session: Object.fromEntries(Object.entries(sessionStorage)),
  cookies: document.cookie,
})"""
# htmx (vendored) records the current path for its history support; that
# path carries the clinic only. No other key may appear.
ALLOWED_SESSION_KEYS: Final = frozenset({"htmx-current-path-for-history"})


@pytest.fixture
def nav_staff(renewal_base_url: str) -> dict[str, str]:
    """One synthetic user per role in clinic A, plus patients in A and in B."""
    del renewal_base_url  # The runner fixture rejects use outside its lifecycle.
    values = {
        "clinic_a": os.environ["CLINIC_RENEWAL_CLINIC_ID"],
        "clinic_b": str(uuid4()),
        "organization": os.environ["CLINIC_RENEWAL_ORGANIZATION_ID"],
        "password": new_password(),
        "patient": str(uuid4()),
        "enrollment": str(uuid4()),
        "foreign_patient": str(uuid4()),
        "foreign_enrollment": str(uuid4()),
    }
    suffix = uuid4().hex[:6]
    # Letters only (names reject digits); unique per test so exact matching
    # never sees an earlier test's patient.
    surname = "".join(chr(ord("a") + int(char, 16)) for char in suffix).title()
    values["patient_name"] = f"{PATIENT_BASE} {surname}"
    values["foreign_name"] = f"{FOREIGN_BASE} {surname}"
    with psycopg.connect(fixture_dsn()) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [values["organization"]],
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_clinic "
            "(id, organization_id, name, crm_uf, timezone) "
            "VALUES (%s, %s, %s, 'SP', 'America/Sao_Paulo')",
            [values["clinic_b"], values["organization"], f"{CLINIC_B} {suffix}"],
        )
        for role in EXPECTED:
            user_id = str(uuid4())
            username = f"ia-{role.replace('_', '-')}-{suffix}"
            values[role] = username
            values[f"{role}_id"] = user_id
            connection.execute(
                "INSERT INTO clinic_app.identity_user "
                "(id, username, password, email, first_name, last_name, is_active, "
                "is_staff, is_superuser, date_joined) "
                "VALUES (%s, %s, %s, %s, '', '', true, false, false, now())",
                [
                    user_id,
                    username,
                    make_password(values["password"]),
                    f"{username}@workspace.invalid",
                ],
            )
            connection.execute(
                "INSERT INTO clinic_app.identity_userclinicrole "
                "(id, user_id, organization_id, clinic_id, role, "
                "workflow_bundle_version) VALUES (%s, %s, %s, %s, %s, 1)",
                [
                    str(uuid4()),
                    user_id,
                    values["organization"],
                    values["clinic_a"],
                    role,
                ],
            )
        for patient, enrollment, clinic, name in (
            (
                values["patient"],
                values["enrollment"],
                values["clinic_a"],
                values["patient_name"],
            ),
            (
                values["foreign_patient"],
                values["foreign_enrollment"],
                values["clinic_b"],
                values["foreign_name"],
            ),
        ):
            connection.execute(
                "INSERT INTO clinic_app.intake_patient "
                "(id,organization_id,full_name,birth_date,full_name_index,created_at) "
                "VALUES (%s,%s,%s,%s,(SELECT blind_index FROM "
                "clinic_app.protected_blind_index(%s,%s,%s) "
                "ORDER BY key_version DESC LIMIT 1),now())",
                [
                    patient,
                    values["organization"],
                    encrypt(connection, "intake.patient.full_name", name.encode()),
                    encrypt(connection, "intake.patient.birth_date", b"1988-02-29"),
                    kek(),
                    PURPOSE,
                    normalized_name_bytes(name),
                ],
            )
            connection.execute(
                "INSERT INTO clinic_app.intake_patientclinicenrollment "
                "(id,organization_id,clinic_id,patient_id,idempotency_key,"
                "create_fingerprint,created_at) VALUES (%s,%s,%s,%s,%s,%s,now())",
                [
                    enrollment,
                    values["organization"],
                    clinic,
                    patient,
                    str(uuid4()),
                    secrets.token_bytes(32),
                ],
            )
        for role in PRIVILEGED:
            key = new_totp_key()
            values[f"{role}_totp"] = key
            seed_totp_device(connection, values[f"{role}_id"], key)
    return values


@pytest.fixture
def nav_browser(renewal_page: Page) -> Browser:
    browser = renewal_page.context.browser
    assert browser is not None
    return browser


def _folder(root: Path) -> Path:
    folder = root / "workspace-navigation"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def _capture(page: Page, root: Path, name: str, *, full_page: bool = True) -> str:
    destination = _folder(root) / f"{name}.png"
    if full_page:
        return full_page_screenshot(page, destination)[0].name
    page.screenshot(path=str(destination), full_page=False)
    destination.chmod(0o600)
    return destination.name


def _sign_in(page: Page, base: str, staff: dict[str, str], role: str) -> None:
    goto_settled(page, f"{base}/auth/login/")
    await_autofocus(page.locator("#id_username"))
    page.locator("#id_username").fill(staff[role])
    page.locator("#id_password").fill(staff["password"])
    # Privileged roles land on the TOTP step first; the others are signed in.
    privileged = role in PRIVILEGED
    click_to_navigate(
        page.locator("button[type=submit]"),
        url="**/auth/verify/**" if privileged else None,
    )
    if privileged:
        with psycopg.connect(fixture_dsn()) as connection:
            reset_totp_device(connection, staff[f"{role}_id"])
        key = bytes.fromhex(staff[f"{role}_totp"])
        page.locator("#id_otp_token").fill(f"{TOTP(key, 30, 0, 6, 0).token():06d}")
        click_to_navigate(page.locator("button[type=submit]"))
    wait_for_signed_in(page)


def _open_by_keyboard(trigger: Locator) -> None:
    """Focus a dialog trigger and press Enter: it opens a dialog, no document."""
    trigger.focus()
    trigger.page.keyboard.press("Enter")


def _modules(page: Page) -> list[str]:
    modules = evaluate_all_js(
        page.locator(".nav-list a[data-module]"),
        "links => links.map(link => link.dataset.module)",
    )
    return [str(module) for module in modules]


def _tab_stops(page: Page, count: int) -> list[str]:
    """Press Tab and name each control it reaches: its module, else its class."""
    stops = []
    for _ in range(count):
        page.keyboard.press("Tab")
        stops.append(
            evaluate_js(
                page,
                "document.activeElement.dataset.module"
                " || document.activeElement.className",
            )
        )
    return stops


def _assert_focus_shown(page: Page, *, partly: bool = False) -> str:
    """The focused control is painted, uncovered and whole in the window; name it.

    With ``partly`` it may reach past an edge of the window, but not leave it.
    """
    shown = evaluate_js(page, FOCUS_SHOWN_JS)
    assert shown["control"] != "BODY", shown
    assert shown["visible"], shown
    assert shown["covered"] == [], shown
    if partly:
        assert shown["inside"] > 0, shown
    else:
        assert shown["top"] >= 0, shown
        assert shown["bottom"] <= shown["height"], shown
    return str(shown["control"])


def _tab_through_the_rail(page: Page) -> None:
    """From the logo: the switcher, the search, ten destinations, then Sair.

    On the way Firefox scrolls only to a stop that is entirely out of view. Sair is
    whole in every engine.
    """
    partly = focus_reveal(page.context, text_entry=False) != "whole"
    page.locator(".nav-brand").focus()
    for _ in range(12):
        page.keyboard.press("Tab")
        _assert_focus_shown(page, partly=partly)
    page.keyboard.press("Tab")
    expect(page.locator(".nav-account a")).to_be_focused()
    _assert_focus_shown(page)
    assert evaluate_js(page, "scrollY") == 0


def _assert_frame(page: Page) -> dict[str, Any]:
    """The rail is one window tall on the left edge; the page starts beside it."""
    frame: dict[str, Any] = evaluate_js(page, FRAME_JS)
    assert frame["rail"]["left"] == 0, frame
    assert (frame["nav"]["top"], frame["nav"]["bottom"]) == (0, frame["height"]), frame
    assert frame["main"]["left"] == frame["rail"]["right"], frame
    assert not frame["sideways"], frame
    return frame


def _assert_rail(page: Page) -> dict[str, Any]:
    """The page stands beside the rail and its title starts near the top.

    Only for a page without a live connection: this suite has no realtime service.
    test_reception.py holds the same budget while the connection is up.
    """
    expect(page.locator("[data-realtime-topic]")).to_have_count(0)
    frame = _assert_frame(page)
    assert frame["title"]["top"] <= MAX_TITLE_TOP_PX, frame
    return frame


def _assert_paper(page: Page) -> None:
    """In print the page names its clinic and starts at the edge of the paper."""
    clinic = page.locator(".nav-clinic").text_content()
    assert clinic
    expect(page.locator(".clinic-brand")).to_be_hidden()
    page.emulate_media(media="print")
    expect(page.locator(".site-header")).to_be_hidden()
    expect(page.locator(".site-footer")).to_be_hidden()
    expect(page.locator(".clinic-brand")).to_be_visible()
    expect(page.locator(".clinic-brand")).to_contain_text(clinic.strip())
    assert evaluate_js(page, FRAME_JS)["main"]["left"] == 0
    page.emulate_media(media="screen")


def _assert_pinned_banner(page: Page) -> None:
    """The banner stays as the page scrolls, under the skip link and the rail."""
    page.locator(".skip-link").focus()
    skip = page.locator(".skip-link").bounding_box()
    assert skip is not None
    rail = evaluate_js(page, FRAME_JS)["rail"]
    assert skip["x"] + skip["width"] <= rail["right"], (skip, rail)
    assert evaluate_js(page, COVERED_SKIP_LINK_JS) == []
    page.mouse.wheel(0, 2000)
    expect(page.locator("[data-patient-banner]")).to_be_in_viewport()
    # A page wider than the window slides under the rail.
    slide = "width => { document.querySelector('main').style.width = width; }"
    evaluate_js(page, slide, "200vw")
    evaluate_js(page, "() => scrollTo(600, 0)")
    page.locator(".nav-brand").focus()
    _assert_focus_shown(page)
    evaluate_js(page, slide, "")


def _assert_banner_on_paper(page: Page) -> None:
    """Paper keeps the patient's name and drops the banner's buttons."""
    banner = page.locator("[data-patient-banner]")
    page.emulate_media(media="print")
    expect(banner).to_have_css("position", "static")
    expect(banner.locator(".patient-banner-name")).to_be_visible()
    expect(banner.locator(".patient-banner-actions")).to_be_hidden()
    page.emulate_media(media="screen")


def _axe(page: Page, base: str, include: list[list[str]] | None = None) -> list[object]:
    if not evaluate_js(page, "typeof window.axe !== 'undefined'"):
        with page.expect_response(f"{base}{AXE_URL}") as loaded:
            page.add_script_tag(url=f"{base}{AXE_URL}")
        assert loaded.value.status == OK
    violations = evaluate_js(page, AXE_RUN_JS, include)
    assert isinstance(violations, list)
    return violations


def _targets(page: Page) -> dict[str, object]:
    result = evaluate_js(page, TARGETS_JS, MIN_TARGET_PX)
    assert isinstance(result, dict)
    return result


def _no_overflow(page: Page) -> bool:
    return bool(evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth"))


def _is_options(query: str) -> Callable[[Response], bool]:
    def matches(response: Response) -> bool:
        if not response.url.endswith("/api/ui/v1/command/search/"):
            return False
        data = response.request.post_data_json
        return (
            response.request.method == "POST"
            and isinstance(data, dict)
            and str(data["q"]).startswith(query)
        )

    return matches


def errors_sink(errors: list[str]) -> Callable[[Error], None]:
    """Collect uncaught page errors of one context."""
    return lambda error: errors.append(str(error))


def _write(root: Path, name: str, payload: object) -> None:
    destination = _folder(root) / name
    destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    destination.chmod(0o600)


def test_every_role_sees_exactly_its_destinations(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    observed: dict[str, list[str]] = {}
    axe_results: dict[str, object] = {}
    captures: list[str] = []
    for role, expected in EXPECTED.items():
        context = nav_browser.new_context(
            locale="pt-BR", viewport={"width": 1280, "height": 900}
        )
        page = context.new_page()
        try:
            _sign_in(page, renewal_base_url, nav_staff, role)
            observed[role] = _modules(page)
            assert observed[role] == expected, role
            expect(page.locator(".nav-command")).to_have_count(1)
            expect(page.locator("#command-palette")).to_have_count(1)
            for key in ("today", "inbox", "messages", "automations", "reports"):
                expect(page.locator(f'[data-module="{key}"]')).to_have_count(
                    int(key in expected)
                )
            # One list and one order: search, the destinations, then Sair.
            assert _tab_stops(page, len(expected) + 4) == [
                "skip-link",
                "nav-brand",
                "nav-command",
                *expected,
                "nav-link",
            ], role
            violations = _axe(page, renewal_base_url)
            axe_results[role] = violations
            assert violations == [], (role, violations)
            for width in ROLE_WIDTHS:
                page.set_viewport_size({"width": width, "height": 900})
                assert _no_overflow(page), (role, width)
                if width >= RAIL_FROM_PX:
                    _assert_rail(page)
                captures.append(
                    _capture(page, renewal_artifact_root, f"role-{role}-{width}")
                )
                _assert_paper(page)
        finally:
            context.close()
    _write(
        renewal_artifact_root,
        "role-matrix.json",
        {
            "expected": EXPECTED,
            "observed": observed,
            "axe": axe_results,
            "captures": captures,
        },
    )


@pytest.mark.parametrize("role", list(TYPED_COMMAND))
def test_fresh_sessions_without_a_clinical_landing_reach_work_by_keyboard(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
    role: str,
) -> None:
    label, path = TYPED_COMMAND[role]
    target = path.format(clinic=nav_staff["clinic_a"])
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 800}
    )
    page = context.new_page()
    try:
        # No module URL is opened: the page shown after sign-in is the start.
        _sign_in(page, renewal_base_url, nav_staff, role)
        page.locator("h1").click()
        page.keyboard.press("Control+k")
        palette = page.locator("#command-palette")
        expect(palette).to_have_attribute("open", "")
        expect(page.locator("#command-palette-input")).to_be_focused()
        query = gettext(label)
        with page.expect_response(_is_options(query)) as found:
            page.keyboard.type(query)
        assert found.value.status == OK
        options = page.locator("#command-palette-input-listbox [role=option]")
        expect(options.first).to_have_attribute("data-href", target)
        assert _targets(page)["small"] == []
        assert _axe(page, renewal_base_url) == []
        palette_capture = _capture(page, renewal_artifact_root, f"palette-{role}-1280")
        page.keyboard.press("ArrowDown")
        with expect_document(page):
            page.keyboard.press("Enter")
        assert page.url == f"{renewal_base_url}{target}"
        landing_capture = _capture(page, renewal_artifact_root, f"keyboard-{role}-1280")
        _write(
            renewal_artifact_root,
            f"keyboard-{role}.json",
            {"destination": target, "captures": [palette_capture, landing_capture]},
        )
    finally:
        context.close()


def test_physician_reaches_the_agenda_by_keyboard(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 800}
    )
    page = context.new_page()
    agenda = f"/scheduling/clinics/{nav_staff['clinic_a']}/agenda/"
    try:
        _sign_in(page, renewal_base_url, nav_staff, "physician")
        page.locator("h1").click()
        page.keyboard.press("Control+k")
        palette = page.locator("#command-palette")
        expect(palette).to_have_attribute("open", "")
        expect(page.locator("#command-palette-input")).to_be_focused()
        with page.expect_response(_is_options("agenda")) as found:
            page.keyboard.type("agenda")
        assert found.value.status == OK
        options = page.locator("#command-palette-input-listbox [role=option]")
        expect(options.first).to_contain_text(gettext("Agenda"))
        assert _targets(page)["small"] == []
        assert _axe(page, renewal_base_url) == []
        palette_capture = _capture(
            page, renewal_artifact_root, "palette-physician-1280"
        )
        page.keyboard.press("ArrowDown")
        expect(page.locator("#command-palette-input")).to_have_attribute(
            "aria-activedescendant", re.compile(r"command-palette-input-opt-")
        )
        with expect_document(page):
            page.keyboard.press("Enter")
        assert page.url == f"{renewal_base_url}{agenda}"
        current = page.locator('a[data-module="agenda"]')
        expect(current).to_have_attribute("aria-current", "page")
        agenda_capture = _capture(page, renewal_artifact_root, "keyboard-agenda-1280")
        # Forced colors drop the fill and the cyan icon: a line marks the place.
        page.emulate_media(forced_colors="active")
        expect(current).to_have_css("text-decoration-line", "underline")
        _capture(page, renewal_artifact_root, "rail-forced-colors-1280")
        page.emulate_media(forced_colors="none")
        # Escape closes and returns focus to the element that opened it.
        trigger = page.locator(".nav-command")
        _open_by_keyboard(trigger)
        expect(palette).to_have_attribute("open", "")
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        expect(palette).not_to_have_attribute("open", "")
        expect(trigger).to_be_focused()
        _write(
            renewal_artifact_root,
            "keyboard-path.json",
            {
                "destination": agenda,
                "captures": [palette_capture, agenda_capture],
                "focus_restored": evaluate_js(
                    page, "document.activeElement.matches('.nav-command')"
                ),
            },
        )
    finally:
        context.close()


def test_reception_pins_a_patient_from_the_palette_at_every_width(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    report: list[dict[str, object]] = []
    for width in WIDTHS:
        context = nav_browser.new_context(
            locale="pt-BR", viewport={"width": width, "height": 900}
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", errors_sink(errors))
        try:
            _sign_in(page, renewal_base_url, nav_staff, "receptionist")
            assert _no_overflow(page), width
            page.locator(".nav-command").click()
            expect(page.locator("#command-palette")).to_have_attribute("open", "")
            with page.expect_response(_is_options("Helena")) as found:
                page.locator("#command-palette-input").fill(nav_staff["patient_name"])
            assert found.value.status == OK
            option = page.locator("#command-palette-input-listbox [data-kind=patient]")
            expect(option).to_have_count(1)
            expect(option).to_contain_text(nav_staff["patient_name"])
            assert _targets(page)["small"] == [], width
            assert _axe(page, renewal_base_url) == [], width
            _capture(page, renewal_artifact_root, f"palette-patient-{width}")
            click_to_navigate(option)
            banner = page.locator("[data-patient-banner]")
            expect(banner).to_contain_text(nav_staff["patient_name"])
            expect(banner.locator(".patient-banner-meta")).to_contain_text(
                re.compile(r"^\d+ ")
            )
            assert nav_staff["patient_name"] not in page.title()
            assert nav_staff["enrollment"] not in page.url
            stored = evaluate_js(page, STORAGE_JS)
            assert stored["local"] == {}
            assert set(stored["session"]) <= ALLOWED_SESSION_KEYS
            kept = json.dumps(stored, ensure_ascii=False)
            for secret in (
                nav_staff["patient_name"],
                nav_staff["enrollment"],
                nav_staff["patient"],
            ):
                assert secret not in kept
            assert _no_overflow(page), width
            # The footer link is part of the checked chrome at every width.
            expect(page.locator(".site-footer a[href]")).to_have_count(1)
            targets = _targets(page)
            assert targets["small"] == [], (width, targets)
            assert _axe(page, renewal_base_url) == [], width
            _capture(page, renewal_artifact_root, f"banner-{width}")
            # From 48rem the banner stays pinned while the page scrolls.
            if width >= PINNED_FROM_PX:
                _assert_pinned_banner(page)
            _assert_banner_on_paper(page)
            report.append({"width": width, "targets": targets, "errors": errors})
            assert not errors
        finally:
            context.close()
    _write(renewal_artifact_root, "banner-report.json", report)


def _add_clinic(staff: dict[str, str], user: str, name: str, *roles: str) -> str:
    """Give one synthetic user another clinic with these roles; return its id."""
    clinic = str(uuid4())
    with psycopg.connect(fixture_dsn()) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [staff["organization"]],
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_clinic "
            "(id, organization_id, name, crm_uf, timezone) "
            "VALUES (%s, %s, %s, 'SP', 'America/Sao_Paulo')",
            [clinic, staff["organization"], name],
        )
        for role in roles:
            connection.execute(
                "INSERT INTO clinic_app.identity_userclinicrole "
                "(id, user_id, organization_id, clinic_id, role, "
                "workflow_bundle_version) VALUES (%s, %s, %s, %s, %s, 1)",
                [
                    str(uuid4()),
                    staff[f"{user}_id"],
                    staff["organization"],
                    clinic,
                    role,
                ],
            )
    return clinic


def _click_middle(page: Page, selector: str) -> None:
    """Click where a person would, whatever takes the click there."""
    box = page.locator(selector).bounding_box()
    assert box is not None
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


@pytest.mark.parametrize("scripts", [True, False], ids=["scripts", "no-scripts"])
def test_focus_that_leaves_the_open_switcher_is_never_covered(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
    scripts: bool,
) -> None:
    """The list of clinics floats over the items below it, in the rail and the band."""
    for name in ("Unidade Norte", "Unidade Sul"):
        _add_clinic(nav_staff, "receptionist", f"{name} {uuid4().hex}", "receptionist")
    context = nav_browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        java_script_enabled=scripts,
    )
    page = context.new_page()
    agenda = f"/scheduling/clinics/{nav_staff['clinic_a']}/agenda/"
    menu = page.locator(".nav-switch-list")
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        for width in (1280, 768):
            page.set_viewport_size({"width": width, "height": 900})
            goto_settled(page, f"{renewal_base_url}{agenda}")
            _open_by_keyboard(page.locator(".nav-switch-summary"))
            expect(menu).to_be_visible()
            # Through both clinics, past them, and back over the same stops.
            clinics = ["nav-link", "nav-link"]
            for stop in (*clinics, "nav-command", "today", "agenda"):
                page.keyboard.press("Tab")
                assert _assert_focus_shown(page) == stop
            for stop in ("today", "nav-command", *clinics):
                page.keyboard.press("Shift+Tab")
                assert _assert_focus_shown(page) == stop
            for stop in ("nav-switch-summary", "nav-brand"):
                page.keyboard.press("Shift+Tab")
                assert _assert_focus_shown(page) == stop
            _capture(
                page,
                renewal_artifact_root,
                f"switcher-left-{width}-{'js' if scripts else 'nojs'}",
                full_page=False,
            )
            # The list is open but away. A click on the clinic brings it back, the
            # next one closes it and a third opens it, also where a click does not
            # focus the summary (Safari).
            expect(menu).to_have_css("opacity", "0")
            _click_middle(page, ".nav-switch-summary")
            expect(menu).to_have_css("opacity", "1")
            expect(menu).to_be_visible()
            _click_middle(page, ".nav-switch-summary")
            expect(menu).to_be_hidden()
            _click_middle(page, ".nav-switch-summary")
            evaluate_js(page, "() => document.activeElement.blur()")
            expect(menu).to_be_visible()
            expect(menu.locator("a").first).to_be_visible()
            expect(menu).to_have_css("opacity", "1")
    finally:
        context.close()


def test_a_short_window_scrolls_the_rail_inside_itself(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    """All ten destinations and a 60-character clinic name, 600px of height."""
    name = f"{LONG_CLINIC} {nav_staff['patient_name'][-6:]}"
    assert len(name) == 60
    clinic = _add_clinic(
        nav_staff, "clinic_admin", name, "clinic_admin", "receptionist"
    )
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 600}
    )
    page = context.new_page()
    try:
        _sign_in(page, renewal_base_url, nav_staff, "clinic_admin")
        availability = f"{renewal_base_url}/scheduling/clinics/{clinic}/availability/"
        goto_settled(page, availability)
        expect(page.locator(".nav-clinic")).to_contain_text(name)
        assert len(_modules(page)) == 10
        frame = _assert_rail(page)
        assert frame["scrolls"], frame
        assert frame["exit"]["bottom"] > frame["height"], frame
        _capture(page, renewal_artifact_root, "rail-short-1280x600", full_page=False)

        # Each stop scrolls into view inside the rail; the page stays where it is.
        _tab_through_the_rail(page)
        frame = _assert_rail(page)
        assert frame["exit"]["top"] >= 0, frame
        assert frame["exit"]["bottom"] <= frame["height"], frame
        _capture(page, renewal_artifact_root, "rail-short-exit", full_page=False)

        # The switcher's menu floats inside the rail and never over the page.
        page.locator(".nav-switch-summary").click()
        menu = page.locator(".nav-switch-list")
        expect(menu).to_have_css("position", "absolute")
        box = menu.bounding_box()
        assert box is not None
        assert box["x"] + box["width"] <= frame["rail"]["right"]
        _capture(page, renewal_artifact_root, "rail-short-switch", full_page=False)

        # The frozen suites zoom with CSS, which leaves the rail layout on and half
        # of the window. On a page as long as a full day every stop is still in it.
        page.set_viewport_size({"width": 1280, "height": 900})
        goto_settled(page, availability)
        evaluate_js(
            page,
            "() => { document.documentElement.style.zoom = '2';"
            " document.querySelector('main').style.minHeight = '300rem'; }",
        )
        _tab_through_the_rail(page)
        frame = _assert_frame(page)
        assert frame["exit"]["top"] >= 0, frame
        assert frame["exit"]["bottom"] <= frame["height"], frame
        _capture(page, renewal_artifact_root, "rail-css-zoom-2", full_page=False)
    finally:
        context.close()


def test_the_agenda_without_live_updates_warns_right_below_its_title(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    """The fallback stays adjacent to the title without displacing it."""
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}
    )
    page = context.new_page()
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        goto_settled(
            page,
            f"{renewal_base_url}/scheduling/clinics/{nav_staff['clinic_a']}/agenda/",
        )
        warning = page.locator("[data-realtime-unavailable]")
        title = page.locator("main h1")
        for width in (1440, 1280, 1024):
            page.set_viewport_size({"width": width, "height": 900})
            expect(warning).to_be_visible()
            frame = _assert_frame(page)
            words = page.locator("main").inner_text().split("\n")
            first = [line.strip() for line in words if line.strip()][:2]
            assert first == [title.inner_text(), warning.inner_text()]
            below = warning.bounding_box()
            heading = title.bounding_box()
            assert below is not None
            assert heading is not None
            assert below["y"] >= heading["y"] + heading["height"], frame
            assert frame["title"]["top"] <= MAX_TITLE_TOP_PX, frame
        _capture(page, renewal_artifact_root, "agenda-warning-1024", full_page=False)
    finally:
        context.close()


def test_a_dark_screen_prints_the_page_alone_in_light_ink(
    nav_browser: Browser,
    renewal_base_url: str,
    nav_staff: dict[str, str],
) -> None:
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}
    )
    page = context.new_page()
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        goto_settled(
            page,
            f"{renewal_base_url}/scheduling/clinics/{nav_staff['clinic_a']}/agenda/",
        )
        names = list(PAPER_TOKENS)
        light = evaluate_js(page, TOKENS_JS, names)
        page.locator("html").evaluate("node => { node.dataset.theme = 'dark'; }")
        dark = evaluate_js(page, TOKENS_JS, names)
        assert all(dark), dark
        assert not set(dark) & set(light), (dark, light)
        expect(page.locator(".shell-subnav")).to_be_visible()

        page.emulate_media(media="print")
        assert evaluate_js(page, TOKENS_JS, names) == light
        expect(page.locator(".shell-subnav")).to_be_hidden()
        page.emulate_media(media="screen")
        _assert_paper(page)
    finally:
        context.close()


def test_unsaved_note_holds_the_patient_until_discarded(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    data = seed_encounter(staff, ENCOUNTER_DAY)
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}
    )
    page = context.new_page()
    base = renewal_base_url
    try:
        _sign_in_physician(page, base, staff)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{ENCOUNTER_DAY}/1/",
        )
        press(page, "open")
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        banner = page.locator("[data-patient-banner]")
        expect(banner).to_contain_text("Paciente Sintético Questionário")
        expect(banner).to_contain_text(gettext("Encounter in progress"))
        assert "Questionário" not in page.title()
        page.locator("#id_subjective").fill("Relato sintético ainda não salvo")
        expect(page.locator("#save-state")).to_have_attribute("data-state", "unsaved")
        encounter_url = page.url

        page.locator(".patient-banner-close").click()
        dialog = page.locator("#context-switch-dialog")
        expect(dialog).to_have_attribute("open", "")
        assert _axe(page, base) == []
        _capture(page, renewal_artifact_root, "unsaved-dialog-1280", full_page=False)
        dialog.locator("[data-context-keep]").click()
        expect(dialog).not_to_have_attribute("open", "")
        assert page.url == encounter_url
        expect(page.locator("#id_subjective")).to_have_value(
            "Relato sintético ainda não salvo"
        )

        page.locator(".patient-banner-close").click()
        expect(dialog).to_have_attribute("open", "")
        click_to_navigate(
            dialog.locator("[data-context-discard]"), url=re.compile(r"/agenda/")
        )
        expect(page.locator("[data-patient-banner]")).to_have_count(0)
        _capture(page, renewal_artifact_root, "after-discard-1280")
    finally:
        context.close()


def _api(page: Page, base: str, body: dict[str, str], *, csrf: bool = True) -> object:
    token = next(
        cookie["value"]
        for cookie in page.context.cookies()
        if cookie["name"] == "csrftoken"
    )
    response = page.request.post(
        f"{base}/api/ui/v1/command/search/",
        data=json.dumps(body),
        headers={
            "Content-Type": "application/json",
            **({"X-CSRFToken": token} if csrf else {}),
        },
    )
    return response.status, response.json()


def test_finance_and_crafted_requests_get_nothing_extra(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    base = renewal_base_url
    outcomes: dict[str, object] = {}
    finance = nav_browser.new_context(locale="pt-BR")
    reception = nav_browser.new_context(locale="pt-BR")
    try:
        page = finance.new_page()
        _sign_in(page, base, nav_staff, "finance")
        outcomes["finance_patient"] = _api(
            page,
            base,
            {"q": nav_staff["patient_name"], "clinic_id": nav_staff["clinic_a"]},
        )
        assert outcomes["finance_patient"] == (OK, [])

        page = reception.new_page()
        _sign_in(page, base, nav_staff, "receptionist")
        nothing = _api(
            page,
            base,
            {"q": "Nome Sintético Inexistente", "clinic_id": nav_staff["clinic_a"]},
        )
        foreign_here = _api(
            page,
            base,
            {"q": nav_staff["foreign_name"], "clinic_id": nav_staff["clinic_a"]},
        )
        foreign_clinic = _api(
            page,
            base,
            {"q": nav_staff["foreign_name"], "clinic_id": nav_staff["clinic_b"]},
        )
        outcomes.update(
            nothing=nothing, foreign_here=foreign_here, foreign_clinic=foreign_clinic
        )
        assert nothing == foreign_here == foreign_clinic == (OK, [])
        no_csrf = _api(page, base, {"q": "agenda"}, csrf=False)
        outcomes["no_csrf"] = no_csrf
        assert no_csrf == (
            FORBIDDEN,
            {"code": "csrf_failed", "message_key": "api.error.csrf_failed"},
        )
        forged = page.request.post(
            f"{base}/workspace/command/run/",
            form={
                "csrfmiddlewaretoken": next(
                    c["value"] for c in reception.cookies() if c["name"] == "csrftoken"
                ),
                "token": secrets.token_urlsafe(18),
            },
        )
        outcomes["forged_token_status"] = forged.status
        assert forged.status == NOT_FOUND
        assert nav_staff["foreign_name"] not in forged.text()
    finally:
        finance.close()
        reception.close()
    _write(renewal_artifact_root, "adversarial.json", outcomes)


def test_palette_page_works_without_javascript(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    context = nav_browser.new_context(
        locale="pt-BR",
        viewport={"width": 375, "height": 900},
        java_script_enabled=False,
    )
    page = context.new_page()
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        click_to_navigate(page.locator(".nav-command"))
        page.locator("#command-q").fill(nav_staff["patient_name"])
        click_to_navigate(page.locator(".command-page-form button[type=submit]"))
        choice = page.locator(
            ".command-page-list button", has_text=nav_staff["patient_name"]
        )
        expect(choice).to_have_count(1)
        _capture(page, renewal_artifact_root, "no-js-results-375")
        click_to_navigate(choice)
        expect(page.locator("[data-patient-banner]")).to_contain_text(
            nav_staff["patient_name"]
        )
        _capture(page, renewal_artifact_root, "no-js-banner-375")
    finally:
        context.close()


# The navigation drain executed by the vendored htmx and tracker on a routed
# probe page. Each path has its own request region (URL ``refresh/<n>``):
# htmx 2.0.10 queues a trigger instead of sending it while the same element
# still holds a request, so a shared region would let one path's lock or queue
# stall the next (RESULT.md, Round 6).
TRACKER_PROBE: Final = "/__realtime-tracker-probe/"
TRACKER_PATHS: Final = (
    "outerHTML swap",
    "plain load",
    "error",
    "abort",
    "timeout",
    "billing poll",
)
TRACKER_REGION: Final = (
    '<div id="probe-region-{n}" hx-get="/__realtime-tracker-probe/refresh/{n}"'
    ' hx-trigger="{trigger} from:body" hx-swap="outerHTML"{marker}>{text}</div>'
)


def _tracker_region(n: int, text: str) -> str:
    billing = TRACKER_PATHS[n] == "billing poll"
    region = TRACKER_REGION.format(
        n=n,
        text=text,
        trigger=f"billing:probe-{n}" if billing else f"rt:probe-{n}",
        marker=' data-poll="2"' if billing else "",
    )
    return f'<div id="payment-status">{region}</div>' if billing else region


TRACKER_PAGE: Final = (
    '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
    '<script src="/static/vendor/htmx/htmx.min.js"></script></head><body>'
    + "".join(_tracker_region(n, "initial") for n in range(len(TRACKER_PATHS)))
    + "</body></html>"
)
# The loadend listener is registered from a window-capture beforeSend, before
# the tracker's document-capture one, so the recorded order is the request's
# end, then the drain. The in-flight check runs in a document-bubble
# beforeSend (after the tracker added the request) and resumes at once, so the
# check itself never leaves the page frozen. The request is kept as
# ``window.__probeXhr`` for the timeout path (``TRACKER_TIMEOUT_JS``).
TRACKER_OBSERVER_JS: Final = """() => {
  const probe = {seq: 0, pending: false, loadend: 0, drained: 0, state: "idle"};
  window.__probe = probe;
  window.addEventListener("htmx:beforeSend", (event) => {
    window.__probeXhr = event.detail.xhr;
    event.detail.xhr.addEventListener("loadend", () => {
      probe.loadend = ++probe.seq;
    }, {once: true});
  }, true);
  document.addEventListener("htmx:beforeSend", () => {
    const answer = window.__clinicRefresh.quiet();
    window.__clinicRefresh.resume();
    probe.pending = answer !== true;
    probe.state = probe.pending ? "pending" : "idle at send";
    if (probe.pending) answer.then(() => {
      probe.drained = ++probe.seq;
      probe.state = "drained";
    });
  });
}"""
TRACKER_RESET_JS: Final = """() => {
  Object.assign(window.__probe,
    {pending: false, loadend: 0, drained: 0, state: "idle"});
}"""
# The timeout path ends the captured request as an XHR timeout does: a
# ``timeout`` event, then ``loadend``. htmx's own ``ontimeout`` handler runs
# (afterRequest, htmx:timeout, lock release) and so does the tracker's own
# ``loadend`` listener on that request. No engine timer is used: WebKit never
# fired ``xhr.timeout`` while a Playwright route held the request (#34 job
# 134483305260). The still-open request is then aborted with htmx's handlers
# detached, so its real end adds no second htmx error.
TRACKER_TIMEOUT_JS: Final = """() => {
  const request = window.__probeXhr;
  request.dispatchEvent(new ProgressEvent("timeout"));
  request.dispatchEvent(new ProgressEvent("loadend"));
  request.onload = request.onerror = request.onabort = request.ontimeout = null;
  request.abort();
}"""
TRACKER_HINT_JS: Final = """(n) => {
  const trigger = document.querySelector(`#probe-region-${n}`)
    .hasAttribute("data-poll") ? "billing:probe-" : "rt:probe-";
  document.body.dispatchEvent(new CustomEvent(trigger + n));
}"""
# What a stall leaves behind: the probe and the region's htmx request lock.
TRACKER_STALL_JS: Final = """(n) => {
  const region = document.getElementById('probe-region-' + n);
  const data = region ? region['htmx-internal-data'] || {} : null;
  return {
    probe: Object.assign({}, window.__probe),
    region: region ? 'present' : 'missing',
    locked: data ? Boolean(data.xhr) : null,
    queued: data && data.queuedRequests ? data.queuedRequests.length : 0,
  };
}"""


def _probe_wait(page: Page, n: int, path: str, condition: str) -> None:
    """Wait on the probe state; a stall names the path and what holds it."""
    try:
        wait_for_js(page, condition)
    except WaitTimeoutError:
        stall = evaluate_js(page, TRACKER_STALL_JS, n)
        pytest.fail(f"tracker path {path!r} stalled on {condition}: {stall}")


def test_realtime_quiet_drains_after_every_request_end(
    renewal_page: Page, renewal_base_url: str
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    held: list[Route] = []  # abort and timeout stay open; the page ends them

    def refresh(route: Route) -> None:
        n = int(route.request.url.rstrip("/").rsplit("/", 1)[1])
        path = TRACKER_PATHS[n]
        if path == "outerHTML swap":
            body = _tracker_region(n, "swapped")
            route.fulfill(status=200, content_type="text/html", body=body)
        elif path in {"plain load", "billing poll"}:
            route.fulfill(status=204)
        elif path == "error":
            route.abort("failed")
        else:
            held.append(route)

    # Routing needs the app worker out of the way (engines.py, WebKit).
    with browser.new_context(service_workers="block") as context:
        page = context.new_page()
        page.route(
            f"{renewal_base_url}{TRACKER_PROBE}",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body=TRACKER_PAGE
            ),
        )
        page.route(f"{renewal_base_url}{TRACKER_PROBE}refresh/*", refresh)
        track_background_refreshes(page)
        goto_settled(page, f"{renewal_base_url}{TRACKER_PROBE}")
        wait_for_js(page, "() => Boolean(window.htmx && window.__clinicRefresh)")
        evaluate_js(page, TRACKER_OBSERVER_JS)
        # Nothing in flight: the quiet answers at once (then the page resumes).
        assert evaluate_js(page, "() => window.__clinicRefresh.quiet()") is True
        evaluate_js(page, "() => window.__clinicRefresh.resume()")

        observed = {}
        for n, path in enumerate(TRACKER_PATHS):
            evaluate_js(page, TRACKER_RESET_JS)
            evaluate_js(page, TRACKER_HINT_JS, n)
            _probe_wait(page, n, path, "() => window.__probe.state !== 'idle'")
            if path == "abort":
                evaluate_js(
                    page, "(n) => htmx.trigger('#probe-region-' + n, 'htmx:abort')", n
                )
            elif path == "timeout":
                evaluate_js(page, TRACKER_TIMEOUT_JS)
            _probe_wait(page, n, path, "() => window.__probe.state === 'drained'")
            probe = evaluate_js(page, "() => window.__probe")
            observed[path] = (
                probe["pending"],
                0 < probe["loadend"] < probe["drained"],
            )
            # The page already ended any held request; release its route too,
            # so nothing from this path is pending when the next one starts.
            while held:
                with contextlib.suppress(PlaywrightError):
                    held.pop().abort()
        # In flight while open, drained on every end, and only after loadend.
        assert observed == dict.fromkeys(TRACKER_PATHS, (True, True))
        # The outerHTML swap replaced its region with a new one of the same id.
        expect(page.locator("#probe-region-0")).to_have_text("swapped")
