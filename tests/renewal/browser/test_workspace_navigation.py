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
from django.template.loader import render_to_string
from django.utils.translation import gettext
from django_otp.oath import TOTP
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from renewal.browser._disclosure import open_form
from renewal.browser._first_viewport import assert_seen, read_seen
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
from renewal.browser.engines import (
    compose_without_committing,
    focus_reveal,
    focuses_dialogs_and_scrollers,
    full_page_screenshot,
)
from renewal.browser.test_availability import _sign_in_physician, availability_staff
from renewal.browser.test_billing import LONG_NAME, seed_patient
from renewal.browser.test_clinical_history import edit as edit_history
from renewal.browser.test_clinical_history import save as save_history
from renewal.browser.test_encounter import press
from renewal.browser.test_encounter import seed as seed_encounter

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        Error,
        Locator,
        Page,
        Response,
        Route,
        ViewportSize,
    )

__all__ = ("availability_staff",)

PATIENT_BASE: Final = "Helena Navegação Sintética"
FOREIGN_BASE: Final = "Otávio Vizinho Sintético"
CLINIC_B: Final = "Clínica Sintética Navegação B"
WIDTHS: Final = (1280, 375, 320)
ROLE_WIDTHS: Final = (1280, 1024, 768, 375, 320)
MIN_TARGET_PX: Final = 44
PINNED_FROM_PX: Final = 768
# From 64rem the navigation is a rail on the left; below it two bars of 56px, the
# lower one with four places and "Mais", which opens the rest.
RAIL_FROM_PX: Final = 1024
MAX_TITLE_TOP_PX: Final = 112
BAR_PX: Final = 56
BAR_PLACES: Final = 4
# Running the clinic: the rail opens this second group with a rule.
MANAGEMENT: Final = ("finance", "operations", "automations", "reports", "settings")
PHONE: Final[ViewportSize] = {"width": 390, "height": 844}
TABLET: Final[ViewportSize] = {"width": 768, "height": 1024}
DESK: Final[ViewportSize] = {"width": 1280, "height": 900}
# A sheet of A4 inside the margins that Chrome leaves.
PAPER: Final[ViewportSize] = {"width": 718, "height": 1000}
# At 390px, how far down the title may start: alone, under section tabs, with a patient
# open, and with both.
PHONE_TITLE_PX: Final = (100, 160, 210, 230)
# Phones, one with its keyboard open, one on its side, and a browser at 400%.
SHORT_WINDOWS: Final[tuple[ViewportSize, ...]] = (
    PHONE,
    {"width": 320, "height": 640},
    {"width": 390, "height": 480},
    {"width": 844, "height": 390},
    {"width": 320, "height": 256},
)
SOAP_FIELDS: Final = frozenset(
    {"id_subjective", "id_objective", "id_assessment", "id_plan"}
)
REGISTRY_FIELDS: Final = frozenset({"id_full_name", "id_birth_date"})
# What a person sets to read with ease, as a window's height and what it does to the
# page: text at 200%, the page at twice its size, and a browser at 400%, which leaves a
# quarter of a desktop window. Two windows are too short for the patient and both bars.
ENLARGED: Final[dict[str, tuple[int, dict[str, str]]]] = {
    "as-is": (640, {}),
    "text-200": (780, {"fontSize": "200%"}),
    "zoom-2": (780, {"zoom": "2"}),
    "browser-400": (256, {}),
    "text-200-short": (480, {"fontSize": "200%"}),
    "browser-400-short": (200, {}),
}


def _views() -> dict[str, tuple[ViewportSize, dict[str, str]]]:
    """Each phone width at each size; a phone with its keyboard open or on its side."""
    keyboard: ViewportSize = {"width": 390, "height": 480}
    side: ViewportSize = {"width": 844, "height": 390}
    views: dict[str, tuple[ViewportSize, dict[str, str]]] = {
        "390-keyboard": (keyboard, {}),
        "side-as-is": (side, {}),
        "side-text-200": (side, {"fontSize": "200%"}),
        "side-zoom-2": (side, {"zoom": "2"}),
    }
    for width in (320, 375, 390):
        for name, (height, style) in ENLARGED.items():
            size: ViewportSize = {"width": width, "height": height}
            views[f"{width}-{name}"] = (size, style)
    return views


VIEWS: Final = _views()
ENLARGE_JS: Final = """(style) => {
  Object.assign(document.documentElement.style, {fontSize: '', zoom: '', ...style});
  scrollTo(0, 0);
}"""
SOCIAL_NAME: Final = "Lia Wanderley"
# With a six-letter suffix this is a 60-character clinic name.
LONG_CLINIC: Final = "Centro Sintético de Especialidades e Exames da Região"
OK: Final = 200
FORBIDDEN: Final = 403
NOT_FOUND: Final = 404
ENCOUNTER_DAY: Final = "2035-07-03"
PHONE_ENCOUNTER_DAY: Final = "2035-07-04"
FORM_ENCOUNTER_DAY: Final = "2035-07-05"
SOCIAL_ENCOUNTER_DAY: Final = "2035-07-09"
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
# The bars of a phone, read without changing the page: where they stand, and for each
# item its target and whether its words fit.
BARS_JS: Final = """() => {
  const box = (el) => {
    const {left, top, right, bottom, width, height} = el.getBoundingClientRect();
    return {left, top, right, bottom, width, height};
  };
  const items = document.querySelectorAll('.nav-list > li > :is(a, button)');
  return {top: box(document.querySelector('.site-header .nav')),
    bar: box(document.querySelector('.nav-list')),
    items: Array.from(items, (el) => ({...box(el),
      name: el.dataset.module || el.className,
      fits: el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight})),
    width: innerWidth, height: innerHeight};
}"""
# The focused control, read without changing the page: whether it is painted at all, at
# how many of three heights it is on top, and where the room for it begins and ends:
# under the patient bar where that is pinned, and above the bottom bar.
FOCUSED_JS: Final = """() => {
  const el = document.activeElement;
  const {left, top, right, bottom, width, height} = el.getBoundingClientRect();
  const clear = [0.1, 0.5, 0.9].filter((part) => el.contains(
    document.elementFromPoint(left + width / 2, top + height * part))).length;
  const edge = (selector, position, side, none) => {
    const pinned = el.closest('main, .site-footer') && document.querySelector(selector);
    return pinned && getComputedStyle(pinned).position === position
      ? pinned.getBoundingClientRect()[side] : none;
  };
  return {control: el.dataset.module || el.id || el.className || el.tagName, clear,
    painted: el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}),
    ceiling: edge('[data-patient-banner]', 'sticky', 'bottom', 0),
    floor: edge('.nav-list', 'fixed', 'top', innerHeight), width: innerWidth,
    left, top, right, bottom, height};
}"""
# The same once the page has drawn it: WebKit scrolls to a field with the next frame.
DRAWN_FOCUS_JS: Final = f"""() => new Promise((done) => requestAnimationFrame(
  () => requestAnimationFrame(() => done(({FOCUSED_JS})()))))"""
# The caret's line in the focused text area, at the start or at the end of its text.
CARET_LINE_JS: Final = """() => new Promise((done) => requestAnimationFrame(
  () => requestAnimationFrame(() => {
    const field = document.activeElement;
    const box = field.getBoundingClientRect();
    const {lineHeight, paddingTop, paddingBottom} = getComputedStyle(field);
    const height = parseFloat(lineHeight);
    const last = field.selectionEnd > 0;
    const top = last ? box.bottom - parseFloat(paddingBottom) - height
      : box.top + parseFloat(paddingTop);
    done({top, bottom: top + height, caret: field.selectionEnd,
      length: field.value.length,
      floor: document.querySelector('.nav-list').getBoundingClientRect().top});
  })))"""
# A Tab that is over before a frame comes, then a late scroll of the browser, perhaps
# with a finger on the page: how far the page has scrolled once that frame is drawn.
SHORT_TAB_JS: Final = """(touched) => new Promise((done) => {
  const field = document.querySelector('#id_assessment');
  const send = (event) => document.activeElement.dispatchEvent(event);
  field.blur();
  send(new KeyboardEvent('keydown', {key: 'Tab', bubbles: true}));
  field.focus({preventScroll: true});
  send(new KeyboardEvent('keyup', {key: 'Tab', bubbles: true}));
  scrollTo(0, 0);
  if (touched) send(new PointerEvent('pointerdown', {bubbles: true}));
  requestAnimationFrame(() => requestAnimationFrame(() => done(scrollY)));
})"""
# One autosave of the note: the line about it and where the focused control stands,
# before, at each change of the line, and once the page has drawn the last one. And
# whether the page scrolled itself: in WebKit that stops a person's scroll, even by 0.
SAVE_JS: Final = """() => new Promise((done) => {
  const line = document.querySelector('#save-state');
  const seen = [];
  const {scrollBy} = window;
  let scrolled = false;
  window.scrollBy = (...by) => { scrolled = true; scrollBy.apply(window, by); };
  const look = () => seen.push({state: line.dataset.state, height: line.offsetHeight,
    top: document.activeElement.getBoundingClientRect().top});
  look();
  new MutationObserver((_, observer) => {
    look();
    if (line.dataset.state !== 'saved') return;
    observer.disconnect();
    window.scrollBy = scrollBy;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      look();
      done({seen, scrolled});
    }));
  }).observe(line, {attributes: true, attributeFilter: ['data-state']});
  document.querySelector('#id_plan').dispatchEvent(new Event('input', {bubbles: true}));
})"""
# Where each part of the patient bar stands, and whether its words fit.
BANNER_JS: Final = """() => {
  const banner = document.querySelector('[data-patient-banner]');
  const part = (el) => {
    const {left, top, right, bottom, width, height} = el.getBoundingClientRect();
    // An inline box has no width of its own to run out of.
    const fits = !el.clientWidth || el.scrollWidth <= el.clientWidth;
    return {text: el.innerText.trim(), left, top, right, bottom, width, height, fits};
  };
  return {name: part(banner.querySelector('.patient-banner-name')),
    age: part(banner.querySelector('.patient-banner-meta')),
    flags: Array.from(banner.querySelectorAll('.patient-banner-flags .badge'), part),
    close: part(banner.querySelector('.patient-banner-close')), width: innerWidth};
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


def _assert_group_rule(page: Page, places: list[str]) -> None:
    """One rule in the rail, above the second group, wherever "Mais" splits the list."""
    ruled = evaluate_all_js(
        page.locator(".nav-list li"),
        "items => items.filter((li) => parseFloat(getComputedStyle(li).borderTopWidth))"
        ".map((li) => li.querySelector('a').dataset.module)",
    )
    first = next((place for place in places if place in MANAGEMENT), places[0])
    assert ruled == ([] if first == places[0] else [first]), places


def _assert_bars(page: Page, places: list[str]) -> None:
    """Below 64rem: one bar at the top, one at the foot with four places and Mais."""
    bars: dict[str, Any] = evaluate_js(page, BARS_JS)
    top, bar, width = bars["top"], bars["bar"], bars["width"]
    assert (top["top"], top["height"]) == (0, BAR_PX), bars
    assert (bar["top"], bar["bottom"]) == (bars["height"] - BAR_PX, bars["height"])
    assert (bar["left"], bar["right"]) == (0, width), bars
    shown = [item["name"] for item in bars["items"]]
    assert shown == [*places[:BAR_PLACES], "nav-more-button"], bars
    # Side by side, none over the next one or past the screen; Firefox rounds a
    # column up by a sixtieth of a pixel.
    end = 0.0
    for item in bars["items"]:
        assert item["fits"], item
        assert min(item["width"], item["height"]) >= MIN_TARGET_PX, item
        assert item["left"] >= end - 0.5, (end, item)
        end = item["right"]
    assert end <= width + 0.5, bars
    seen = assert_seen(page.locator(".nav-list > li > :is(a, button)"))
    assert len(seen) == len(shown), seen


def _assert_focus_clear(page: Page, *, scripts: bool = True) -> str:
    """Neither a bar nor the open menu hides the focused control; return its name.

    A control taller than the room between the bars shows its first line. A page
    without scripts has no frames to wait for and keeps the engine's own scroll, which
    leaves a control where it is while a part of it shows.
    """
    focused = evaluate_js(page, DRAWN_FOCUS_JS if scripts else FOCUSED_JS)
    assert focused["painted"], focused
    if not scripts:
        whole = focus_reveal(page.context, text_entry=True) == "whole"
        assert focused["clear"] >= (3 if whole else 1), focused
        return str(focused["control"])
    ceiling, floor = focused["ceiling"], focused["floor"]
    assert focused["top"] >= ceiling - 0.5, focused
    if focused["right"] - focused["left"] <= focused["width"]:
        assert focused["left"] >= -0.5, focused
        assert focused["right"] <= focused["width"] + 0.5, focused
    if focused["height"] <= floor - ceiling:
        assert focused["bottom"] <= floor + 0.5, focused
        assert focused["clear"] == 3, focused
    else:
        assert focused["top"] + MIN_TARGET_PX <= floor, focused
        assert focused["clear"] >= 1, focused
    return str(focused["control"])


def _tab_through_the_page(page: Page, *, back: bool = False) -> list[str]:
    """Tab from the search to the footer, or back; nothing hides any stop on the way."""
    start, end = page.locator(".nav-command"), page.locator(".site-footer a")
    if back:
        start, end = end, start
    start.focus()
    stops: list[str] = []
    for _ in range(120):
        if back:
            page.keyboard.press("Shift+Tab")
        else:
            page.keyboard.press("Tab")
        stops.append(_assert_focus_clear(page))
        if evaluate_js(end, "el => el === document.activeElement"):
            return stops
    raise AssertionError(stops)


def _title_top(page: Page) -> float:
    title = page.locator("main h1")
    assert_seen(title)
    box = title.bounding_box()
    assert box is not None
    return box["y"]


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


def _flag_sizes(page: Page) -> list[tuple[float, float]]:
    flags = evaluate_js(page, BANNER_JS)["flags"]
    return [(flag["width"], flag["height"]) for flag in flags]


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
            # The frame is measured on a page that is never live: this suite has no
            # realtime service, and the warning on the agenda moves its title.
            goto_settled(page, f"{renewal_base_url}/auth/protected/")
            for width in ROLE_WIDTHS:
                page.set_viewport_size({"width": width, "height": 900})
                assert _no_overflow(page), (role, width)
                if width >= RAIL_FROM_PX:
                    _assert_rail(page)
                    _assert_group_rule(page, expected)
                else:
                    _assert_bars(page, expected)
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


def _hold_palette_search(page: Page, endpoint: str) -> list[Route]:
    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    page.route(endpoint, hold)
    return held


def test_palette_searches_while_composition_is_open(
    nav_browser: Browser, renewal_base_url: str, nav_staff: dict[str, str]
) -> None:
    with nav_browser.new_context(locale="pt-BR", service_workers="block") as context:
        page = context.new_page()
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        page.keyboard.press("Control+k")
        query = page.locator("#command-palette-input")
        expect(query).to_be_focused()
        query.fill("agenda")
        expect(page.locator("#command-palette [role=option]").first).to_be_visible()
        query.select_text()
        evaluate_js(
            query,
            """field => {
              window.composing = false;
              field.addEventListener("input", e => window.composing = e.isComposing);
              field.addEventListener("compositionend", () => window.composing = false);
            }""",
        )
        name = nav_staff["patient_name"]
        endpoint = f"{renewal_base_url}/api/ui/v1/command/search/"
        held = _hold_palette_search(page, endpoint)
        with page.expect_request(endpoint):
            compose_without_committing(query, name)
        expect(page.locator("#command-palette [role=option]")).to_have_count(0)
        assert evaluate_js(page, "window.composing") is True
        with page.expect_response(_is_options(name)):
            held.pop().continue_()
        patient = page.locator("#command-palette [data-kind=patient]")
        expect(patient).to_contain_text(name)
        assert evaluate_js(page, "window.composing") is True
        click_to_navigate(patient)
        expect(page.locator("[data-patient-banner]")).to_contain_text(name)


def test_editing_a_search_cannot_pin_the_previous_patient(
    nav_browser: Browser, renewal_base_url: str, nav_staff: dict[str, str]
) -> None:
    with nav_browser.new_context(locale="pt-BR", service_workers="block") as context:
        page = context.new_page()
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        start = page.url
        page.keyboard.press("Control+k")
        query = page.locator("#command-palette-input")
        query.fill(nav_staff["patient_name"])
        patient = page.locator("#command-palette [data-kind=patient]")
        expect(patient).to_be_visible()
        page.keyboard.press("ArrowDown")
        expect(patient).to_have_attribute("aria-selected", "true")

        endpoint = f"{renewal_base_url}/api/ui/v1/command/search/"
        held = _hold_palette_search(page, endpoint)
        with page.expect_request(endpoint):
            query.fill("agenda")
        # Only the second Enter, after a successful retry, may navigate.
        with expect_document(page):
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
            other = context.new_page()
            goto_settled(other, start)
            expect(other.locator("[data-patient-banner]")).to_have_count(0)
            expect(query).to_have_value("agenda")
            assert query.get_attribute("aria-activedescendant") is None
            options = page.locator("#command-palette [role=option]")
            expect(options).to_have_count(0)
            status = page.locator("#command-palette-input-status")
            expect(status).to_have_text(gettext("Searching…"))
            held.pop().abort()
            expect(status).to_have_text(gettext("Search failed. Try again."))
            page.keyboard.press("ArrowDown")
            expect(options).to_have_count(0)
            page.unroute(endpoint)
            query.fill("Agenda")
            expect(options.first).to_contain_text(gettext("Agenda"))
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
        expect(page.locator('[data-module="agenda"]')).to_have_attribute(
            "aria-current", "page"
        )
        expect(page.locator("[data-patient-banner]")).to_have_count(0)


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


@pytest.mark.parametrize("scripts", [True, False], ids=["scripts", "no-scripts"])
def test_a_tap_on_mais_opens_the_rest_right_above_the_bar(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
    scripts: bool,
) -> None:
    """The browser itself opens the menu, so it works without scripts too."""
    context = nav_browser.new_context(
        locale="pt-BR", viewport=PHONE, java_script_enabled=scripts
    )
    page = context.new_page()
    form = f"/intake/clinics/{nav_staff['clinic_a']}/patients/new/"
    more, menu = page.locator(".nav-more-button"), page.locator("#nav-more")
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        for size in (PHONE, TABLET):
            page.set_viewport_size(size)
            goto_settled(page, f"{renewal_base_url}{form}")
            expect(menu).to_be_hidden()
            more.click()
            expect(menu).to_be_visible()
            box, bar = menu.bounding_box(), page.locator(".nav-list").bounding_box()
            assert box is not None
            assert bar is not None
            assert box["y"] + box["height"] == pytest.approx(bar["y"], abs=0.5)
            assert box["x"] >= 0
            assert box["x"] + box["width"] == size["width"]
            held = assert_seen(menu.locator(".nav-link, .nav-user"))
            assert len(held) == len(EXPECTED["receptionist"]) - BAR_PLACES + 2, held
            assert _targets(page)["small"] == []
            if scripts:
                assert _axe(page, renewal_base_url) == []
            name = f"mais-{size['width']}-{'js' if scripts else 'nojs'}"
            _capture(page, renewal_artifact_root, name, full_page=False)
            more.click()
            expect(menu).to_be_hidden()

        # It leads to every place that it holds, and is marked while one is open.
        expect(more).not_to_have_attribute("data-current", "")
        more.click()
        click_to_navigate(page.locator('a[data-module="settings"]'))
        assert page.url.endswith(f"/{nav_staff['clinic_a']}/settings/")
        expect(more).to_have_attribute("data-current", "")
        expect(menu).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize("scripts", [True, False], ids=["scripts", "no-scripts"])
def test_the_open_menu_gives_way_to_the_keyboard(
    nav_browser: Browser,
    renewal_base_url: str,
    nav_staff: dict[str, str],
    scripts: bool,
) -> None:
    """Through all that "Mais" holds and on into the form, nothing hides the focus."""
    context = nav_browser.new_context(
        locale="pt-BR", viewport=PHONE, java_script_enabled=scripts
    )
    page = context.new_page()
    form = f"/intake/clinics/{nav_staff['clinic_a']}/patients/new/"
    more, menu = page.locator(".nav-more-button"), page.locator("#nav-more")
    held = [*EXPECTED["receptionist"][BAR_PLACES:], "nav-link"]
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        for size in (PHONE, TABLET):
            page.set_viewport_size(size)
            goto_settled(page, f"{renewal_base_url}{form}")
            _open_by_keyboard(more)
            expect(menu).to_be_visible()
            page.keyboard.press("Escape")
            expect(menu).to_be_hidden()
            expect(more).to_be_focused()
            # It also takes over from a click, even one on the drawing.
            more.locator("svg").click(force=True)
            for stop in held:
                page.keyboard.press("Tab")
                assert _assert_focus_clear(page, scripts=scripts) == stop
            # The menu stays open but clears away while the focus is in the page.
            page.keyboard.press("Tab")
            expect(menu).to_have_css("opacity", "0")
            if scripts:
                # Through the whole form, every part of its date field included.
                for _ in range(8):
                    page.keyboard.press("Tab")
                    _assert_focus_clear(page)
                    expect(menu).to_have_css("opacity", "0")
                for _ in range(8):
                    page.keyboard.press("Shift+Tab")
            page.keyboard.press("Shift+Tab")
            assert _assert_focus_clear(page, scripts=scripts) == "nav-link"
            page.keyboard.press("Escape")
            expect(menu).to_be_hidden()
            expect(more).to_be_focused()
    finally:
        context.close()


def _assert_held_tab_hides_nothing(page: Page) -> None:
    """The key repeats without a release; every stop on the way still shows."""
    page.locator(".nav-command").focus()
    stops = []
    for _ in range(40):
        page.keyboard.down("Tab")
        stops.append(_assert_focus_clear(page))
        if stops[-1] == "id_plan":
            break
    page.keyboard.up("Tab")
    assert set(stops) >= SOAP_FIELDS, stops


def _assert_a_short_tab_counts(page: Page) -> None:
    """It brings the field into view too, but moves nothing under a finger."""
    evaluate_js(page, SHORT_TAB_JS, arg=False)
    assert _assert_focus_clear(page) == "id_assessment"
    assert evaluate_js(page, SHORT_TAB_JS, arg=True) == 0


def _assert_caret_line_shows(page: Page) -> None:
    """Back in a filled field that is taller than the room, the caret's line shows."""
    note = page.locator("#id_subjective")
    note.fill("Linha da consulta com texto suficiente para dobrar. " * 40)
    note.press("Control+End")
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    expect(note).to_be_focused()
    line = evaluate_js(page, CARET_LINE_JS)
    assert line["bottom"] <= line["floor"] + 0.5, line
    assert line["top"] >= -0.5, line


def _assert_a_save_moves_nothing(page: Page) -> None:
    """The line about it grows below the note, but what has the focus stays in place."""
    expect(page.locator("#save-state")).to_have_attribute("data-state", "saved")
    # The last stop, where no engine makes up for the line, then the note: under a field
    # in use the line has its room.
    for control, grows in ((".site-footer a", True), ("#id_plan", False)):
        page.locator(control).focus()
        evaluate_js(page, DRAWN_FOCUS_JS)
        save = evaluate_js(page, SAVE_JS)
        before, *after = save["seen"]
        saving = [look for look in after if look["state"] == "saving"]
        assert saving, after
        assert (saving[0]["height"] > before["height"]) is grows, (before, after)
        assert save["scrolled"] is grows, save
        for look in after:
            assert look["top"] == pytest.approx(before["top"], abs=1), (before, after)


def test_every_field_of_a_real_form_stops_above_the_bar(
    nav_browser: Browser,
    renewal_base_url: str,
    nav_staff: dict[str, str],
    availability_staff: dict[str, str],
) -> None:
    """Tab through a consultation, a registration and the settings, before typing.

    The settings have note fields that a short window cannot show whole.
    """
    base, clinic = renewal_base_url, nav_staff["clinic_a"]
    data = seed_encounter(availability_staff, FORM_ENCOUNTER_DAY)
    context = nav_browser.new_context(locale="pt-BR", viewport=PHONE)
    page = track_background_refreshes(context.new_page())
    try:
        _sign_in_physician(page, base, availability_staff)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{clinic}/agenda/day/{FORM_ENCOUNTER_DAY}/1/",
        )
        press(page, "open")
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        for size in SHORT_WINDOWS:
            page.set_viewport_size(size)
            assert set(_tab_through_the_page(page)) >= SOAP_FIELDS, size
        page.set_viewport_size({"width": 390, "height": 480})
        _assert_held_tab_hides_nothing(page)
        _assert_a_short_tab_counts(page)
        page.set_viewport_size({"width": 320, "height": 256})
        evaluate_js(page, ENLARGE_JS, {"fontSize": "200%"})
        _assert_caret_line_shows(page)
        # A phone on its side with text at 200% still has room for one field.
        page.set_viewport_size({"width": 844, "height": 390})
        evaluate_js(page, ENLARGE_JS, {"fontSize": "200%"})
        assert set(_tab_through_the_page(page)) >= SOAP_FIELDS
        _assert_a_save_moves_nothing(page)
    finally:
        context.close()
    for role, path, fields in (
        ("receptionist", f"/intake/clinics/{clinic}/patients/new/", REGISTRY_FIELDS),
        ("clinic_admin", f"/clinics/{clinic}/settings/", SOAP_FIELDS),
    ):
        context = nav_browser.new_context(locale="pt-BR", viewport=PHONE)
        page = context.new_page()
        try:
            _sign_in(page, base, nav_staff, role)
            goto_settled(page, f"{base}{path}")
            if role == "clinic_admin":
                open_form(page.locator('[data-settings-form="specialty"]'))
            for size in SHORT_WINDOWS:
                page.set_viewport_size(size)
                assert set(_tab_through_the_page(page)) >= fields, (path, size)
            page.set_viewport_size(PHONE)
            assert set(_tab_through_the_page(page, back=True)) >= fields, path
        finally:
            context.close()


def _as_before_popover(route: Route) -> None:
    """Serve what a browser without popover makes of the page: iOS 16, for one.

    It ignores both attributes, drops every rule that names :popover-open and applies
    the @supports block that asks for its absence.
    """
    response = route.fetch()
    body = response.text()
    assert "popover" in body
    for modern, old in (
        ('popovertarget="nav-more"', ""),
        ('id="nav-more" popover>', 'id="nav-more">'),
        ("@supports not selector(:popover-open)", "@supports selector(:focus)"),
        (":popover-open", ":unknown-to-it"),
    ):
        body = body.replace(modern, old)
    route.fulfill(response=response, body=body)


def test_a_browser_without_popover_scrolls_its_bar_through_every_place(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    # Routing needs the app worker out of the way (engines.py, WebKit).
    context = nav_browser.new_context(
        locale="pt-BR", viewport=PHONE, service_workers="block"
    )
    page = context.new_page()
    path = f"/intake/clinics/{nav_staff['clinic_a']}/patients/new/"
    places = EXPECTED["receptionist"]
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        page.route("**/static/css/clinic-os-shell.css", _as_before_popover)
        page.route(f"{renewal_base_url}{path}", _as_before_popover)
        for width in (390, 320, 768):
            page.set_viewport_size({"width": width, "height": 844})
            goto_settled(page, f"{renewal_base_url}{path}")
            expect(page.locator(".nav-more-button")).to_be_hidden()
            assert _no_overflow(page), width
            bar = page.locator(".nav-list").bounding_box()
            assert bar is not None
            assert (bar["y"], bar["height"]) == (844 - BAR_PX, BAR_PX)
            # By touch: every item scrolls into the bar, with all of its words.
            links = page.locator(".nav-list a")
            assert links.count() == len(places) + 1
            for link in links.all():
                link.scroll_into_view_if_needed()
                box = link.bounding_box()
                assert box is not None
                assert box["x"] >= -0.5, box
                assert box["x"] + box["width"] <= width + 0.5, box
                assert box["y"] >= bar["y"], box
                assert box["width"] >= MIN_TARGET_PX, box
                assert_seen(link)
            _capture(
                page, renewal_artifact_root, f"no-popover-{width}", full_page=False
            )
            # By keyboard, in the same order. Firefox also stops on the bar itself.
            page.locator(".nav-command").focus()
            for place in (*places, "nav-link"):
                page.keyboard.press("Tab")
                stop = _assert_focus_clear(page)
                if stop == "nav-list" and focuses_dialogs_and_scrollers(context):
                    page.keyboard.press("Tab")
                    stop = _assert_focus_clear(page)
                assert stop == place
            # The end of the page stays above the bar.
            page.locator(".site-footer a").focus()
            assert evaluate_js(page, FOCUSED_JS)["bottom"] <= bar["y"]
        click_to_navigate(page.locator('a[data-module="settings"]'))
        assert page.url.endswith("/settings/")
        # Beside the page such a browser has the whole rail.
        page.set_viewport_size({"width": 1280, "height": 900})
        goto_settled(page, f"{renewal_base_url}{path}")
        for place in places:
            expect(page.locator(f'a[data-module="{place}"]')).to_be_visible()
        expect(page.locator(".nav-more-button")).to_be_hidden()
    finally:
        context.close()


def test_the_focus_outlives_the_change_between_bars_and_rail(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    """A tablet turns, or a window grows, with the focus or the menu in either."""
    wide: ViewportSize = {"width": 1180, "height": 820}
    narrow: ViewportSize = {"width": 820, "height": 1180}
    context = nav_browser.new_context(locale="pt-BR", viewport=wide)
    page = context.new_page()
    more, menu = page.locator(".nav-more-button"), page.locator("#nav-more")
    held = EXPECTED["receptionist"][BAR_PLACES:]
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        expect(more).to_be_hidden()
        # A link that the bar has no room for keeps the focus, in the open list.
        page.locator('a[data-module="operations"]').focus()
        for size in (narrow, wide, narrow):
            page.set_viewport_size(size)
            assert _assert_focus_clear(page) == "operations"
        page.keyboard.press("Tab")
        assert _assert_focus_clear(page) == "settings"
        page.locator(".nav-brand").focus()
        expect(menu).to_be_hidden()

        # "Mais" itself stays for as long as it has the focus.
        more.focus()
        page.set_viewport_size(wide)
        assert _assert_focus_clear(page) == "nav-more-button"
        page.keyboard.press("Tab")
        assert _assert_focus_clear(page) == held[0]
        expect(more).to_be_hidden()

        # An open menu goes to the foot of the rail, with every place still in view.
        page.set_viewport_size(narrow)
        _open_by_keyboard(more)
        page.keyboard.press("Tab")
        page.set_viewport_size(wide)
        assert _assert_focus_clear(page) == held[0]
        _capture(page, renewal_artifact_root, "rail-menu-open", full_page=False)
        rail = evaluate_js(page, FRAME_JS)["rail"]
        for place in EXPECTED["receptionist"]:
            box = page.locator(f'a[data-module="{place}"]').bounding_box()
            assert box is not None, place
            assert box["x"] + box["width"] <= rail["right"], place
        assert _no_overflow(page)
        page.keyboard.press("Escape")
        assert _modules(page) == EXPECTED["receptionist"]
        for place in EXPECTED["receptionist"]:
            expect(page.locator(f'a[data-module="{place}"]')).to_be_visible()
    finally:
        context.close()


def test_a_phone_page_starts_right_under_its_top_bar(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    """The title's budget alone, under section tabs, with a patient open, and both."""
    alone, tabbed, patient, both = PHONE_TITLE_PX
    context = nav_browser.new_context(locale="pt-BR", viewport=PHONE)
    page = context.new_page()
    registry = f"{renewal_base_url}/intake/clinics/{nav_staff['clinic_a']}/patients/"
    preferences = f"{renewal_base_url}/account/preferences/"
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        goto_settled(page, preferences)
        assert _title_top(page) <= alone
        goto_settled(page, registry)
        expect(page.locator(".shell-subnav")).to_be_visible()
        assert _title_top(page) <= tabbed
        page.locator(".nav-command").click()
        with page.expect_response(_is_options("Helena")) as found:
            page.locator("#command-palette-input").fill(nav_staff["patient_name"])
        assert found.value.status == OK
        click_to_navigate(
            page.locator("#command-palette-input-listbox [data-kind=patient]")
        )
        # The registry hides the pin without clearing the session. Messages
        # shows both the tabs and the patient, but not actions for that patient.
        assert page.url == registry
        banner = page.locator("[data-patient-banner]")
        expect(banner).to_have_count(0)
        assert _title_top(page) <= tabbed
        goto_settled(page, preferences)
        expect(banner).to_be_visible()
        expect(banner).to_contain_text(nav_staff["patient_name"])
        expect(banner.locator("button")).to_have_count(4)
        assert _title_top(page) <= patient
        goto_settled(
            page, f"{renewal_base_url}/clinics/{nav_staff['clinic_a']}/messages/"
        )
        expect(page.locator(".shell-subnav")).to_be_visible()
        expect(banner).to_be_visible()
        expect(banner).to_contain_text(nav_staff["patient_name"])
        expect(banner.locator("button")).to_have_count(1)
        expect(banner.locator(".patient-banner-close")).to_be_visible()
        assert _title_top(page) <= both
        _capture(page, renewal_artifact_root, "phone-title-patient", full_page=False)
    finally:
        context.close()


def test_a_long_section_row_scrolls_and_leaves_the_page_at_its_top(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    """Five sections take one row on a phone, several beside the rail."""
    context = nav_browser.new_context(locale="pt-BR", viewport=PHONE)
    page = context.new_page()
    path = f"/clinics/{nav_staff['clinic_a']}/settings/urgent-coverage/"
    current = page.locator('.shell-subnav a[aria-current="page"]')
    try:
        _sign_in(page, renewal_base_url, nav_staff, "clinic_admin")
        for size in (PHONE, DESK):
            page.set_viewport_size(size)
            goto_settled(page, f"{renewal_base_url}{path}")
            assert page.locator(".shell-subnav a").count() == 5
            assert evaluate_js(page, "scrollY") == 0
            assert _no_overflow(page)
            _capture(
                page,
                renewal_artifact_root,
                f"section-row-{size['width']}",
                full_page=False,
            )
            if size == PHONE:
                assert _title_top(page) <= PHONE_TITLE_PX[1]
                opens = "CSS.supports('scroll-initial-target', 'nearest')"
                if evaluate_js(page, opens):
                    expect(current).to_be_in_viewport(ratio=0.99)
                    assert_seen(current)
            else:
                expect(current).to_be_in_viewport(ratio=0.99)
                assert_seen(current)
    finally:
        context.close()


def test_phone_bars_hold_in_forced_colors_and_without_motion(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    nav_staff: dict[str, str],
) -> None:
    context = nav_browser.new_context(
        locale="pt-BR",
        viewport=PHONE,
        forced_colors="active",
        reduced_motion="reduce",
    )
    page = context.new_page()
    more, menu = page.locator(".nav-more-button"), page.locator("#nav-more")
    current = page.locator('.nav-more-list a[aria-current="page"]')
    try:
        _sign_in(page, renewal_base_url, nav_staff, "receptionist")
        goto_settled(
            page,
            f"{renewal_base_url}/scheduling/clinics/{nav_staff['clinic_a']}/settings/",
        )
        more.click()
        # Without the shadow and the fill, a line edges what floats and marks the place.
        for marked in (more, current):
            expect(marked).to_have_css("text-decoration-line", "underline")
        for floating in (page.locator(".nav-list"), menu):
            expect(floating).to_have_css("border-top-style", "solid")
            expect(floating).to_have_css("border-top-width", "1px")
        # Nothing in either bar moves.
        for part in (more, current, menu, page.locator(".nav-command")):
            expect(part).to_have_css("transition-duration", "0s")
            expect(part).to_have_css("animation-name", "none")
        assert evaluate_js(page, "document.getAnimations().length") == 0
        _capture(page, renewal_artifact_root, "mais-forced-colors", full_page=False)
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
        # Without a patient the physician is back on the day.
        click_to_navigate(
            dialog.locator("[data-context-discard]"),
            url=f"{base}/clinics/{staff['clinic_a']}/today/",
        )
        expect(page.locator("[data-patient-banner]")).to_have_count(0)
        _capture(page, renewal_artifact_root, "after-discard-1280")
    finally:
        context.close()


# Whether the allergy, and nothing else, lies over these corners of the name, and over
# both ends of each line: half a name beside it could be read as another one.
UNDER_ALLERGY_JS: Final = """(corners) => corners.length > 0 && corners.every(
  ([x, y]) => document.elementFromPoint(x, y)
      ?.closest('.patient-banner-flags li:first-child')
    && corners.filter(([, other]) => other === y).length === 2)"""


def assert_who_and_allergy_together(
    page: Page, also: Callable[[], object] | None = None
) -> None:
    """Both show when the page opens, and until the name leaves the window.

    It leaves by the top edge, or under the pinned allergy and nothing else.
    ``also`` looks at what has to show with them, at every step of the scroll.
    """
    both = page.locator(
        "[data-patient-banner] :is(.patient-banner-name, .badge--error)"
    )
    assert len(assert_seen(both)) == 2
    for top in range(0, 1200, 30):
        evaluate_js(page, "(top) => scrollTo(0, top)", top)
        if also is not None:
            also()
        name = read_seen(both.first)[0]
        if name["outside"] or evaluate_js(page, UNDER_ALLERGY_JS, name["covered"]):
            break
        assert len(assert_seen(both)) == 2
    evaluate_js(page, "() => scrollTo(0, 0)")


def _register_with_social_name(page: Page, base: str, clinic: str) -> dict[str, str]:
    """Register the patient with both names in the real form; return the new ids."""
    goto_settled(page, f"{base}/intake/clinics/{clinic}/patients/new/")
    page.locator("#id_full_name").fill(LONG_NAME)
    page.locator("#id_birth_date").fill("1990-05-17")
    page.locator("#id_social_name").fill(SOCIAL_NAME)
    form = page.locator("form:has(#id_full_name)")
    click_to_navigate(form.locator('button[type="submit"]').last)
    with psycopg.connect(fixture_dsn()) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [os.environ["CLINIC_RENEWAL_ORGANIZATION_ID"]],
        )
        row = connection.execute(
            "SELECT patient_id::text, id::text "
            "FROM clinic_app.intake_patientclinicenrollment WHERE clinic_id = %s",
            [clinic],
        ).fetchone()
    assert row is not None
    return {"patient": row[0], "enrollment": row[1]}


def open_hardest_patient(
    page: Page, base: str, staff: dict[str, str], day: str, *, social: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    """Open a real visit of the patient who needs the most room.

    A 61-character name, two allergies recorded in the real form and a visit in
    progress, in one of two clinics, with a name of 60 characters. With ``social`` the
    patient goes by a social name and the long one is the legal name. Return the staff
    as that clinic knows them, and the visit.
    """
    name = f"{LONG_CLINIC} {uuid4().hex[:6]}"
    roles = ("physician", "receptionist") if social else ("physician",)
    clinic = _add_clinic(staff, "physician_a", name, *roles)
    there = {**staff, "clinic_a": clinic}
    _sign_in_physician(page, base, staff)
    patient = (
        _register_with_social_name(page, base, clinic)
        if social
        else seed_patient(there, LONG_NAME)
    )
    visit = seed_encounter(there, day, patient=patient)
    goto_settled(page, f"{base}/scheduling/clinics/{clinic}/agenda/day/{day}/1/")
    press(page, "open")
    page.locator("#template-id").select_option(visit["specialty"])
    press(page, "template")
    history = page.locator('form[action$="/history/"] button[value="open"]')
    click_to_navigate(history)
    for allergen in ("Dipirona sintética", "Látex sintético"):
        edit_history(page, "allergy", "new")
        page.locator("#id_description").fill(allergen)
        page.locator("#id_reason").fill("Relato sintético")
        save_history(page)
    goto_settled(page, f"{base}/ehr/clinics/{clinic}/encounter/")
    return there, visit


def _assert_two_line_banner(page: Page, width: int) -> None:
    """At an ordinary text size: who first, then the allergy beside the cross."""
    assert_seen(page.locator(".patient-banner-meta, .patient-banner .badge--error"))
    banner = evaluate_js(page, BANNER_JS)
    name, age, close = (banner[part] for part in ("name", "age", "close"))
    allergy, visit = banner["flags"]
    assert name["text"] == LONG_NAME
    assert allergy["text"] == "Alergias: Látex sintético e mais 1"
    # The page is the visit in progress, so only a screen reader is told so here.
    assert visit["text"] == gettext("Encounter in progress")
    # All of it, in the window: who first, then the allergy with the cross.
    for part in (name, age, allergy, close):
        assert part["fits"], (width, part)
        assert part["left"] >= 0, (width, part)
        assert part["right"] <= width, (width, part)
    assert max(name["bottom"], age["bottom"]) <= allergy["top"], banner
    assert allergy["right"] <= close["left"], banner
    assert close["top"] < allergy["bottom"], banner
    assert allergy["top"] < close["bottom"], banner
    assert min(close["width"], close["height"]) >= MIN_TARGET_PX, banner


def _assert_the_line_opens_every_allergy(page: Page) -> None:
    """A phone's line counts what it has no room for; behind it stands each by name."""
    page.locator(".patient-banner-allergies > summary").focus()
    names = page.locator('.patient-banner-allergies [role="listitem"]')
    page.keyboard.press("Space")
    assert assert_seen(names)
    expect(names).to_have_text(["Látex sintético", "Dipirona sintética"])
    page.keyboard.press("Space")
    expect(names.first).to_be_hidden()


def _assert_toast_shows_with_both(page: Page) -> None:
    """No page mounts a toast yet; the first one that does must not lose it here."""
    toasts = [{"tone": "error", "message": "Falha ao salvar. Tente novamente."}]
    region = render_to_string("includes/components/announcer.html", {"toasts": toasts})
    page.set_viewport_size({"width": 390, "height": 780})
    evaluate_js(page, ENLARGE_JS, {"fontSize": "200%"})
    evaluate_js(
        page, "(html) => document.body.insertAdjacentHTML('beforeend', html)", region
    )
    assert_seen(page.locator(".toast-message"))
    assert_who_and_allergy_together(page)
    evaluate_js(page, "() => document.querySelector('[data-toast-region]').remove()")


@pytest.mark.parametrize("social", [False, True], ids=["one-name", "social-name"])
def test_the_phone_patient_bar_never_cuts_a_name_or_an_allergy(
    nav_browser: Browser,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    social: bool,
) -> None:
    """Who it is and the allergy are seen together, whatever the size of the text."""
    day = SOCIAL_ENCOUNTER_DAY if social else PHONE_ENCOUNTER_DAY
    context = nav_browser.new_context(
        locale="pt-BR", viewport={"width": 320, "height": 640}
    )
    page = track_background_refreshes(context.new_page())
    base = renewal_base_url
    try:
        open_hardest_patient(page, base, availability_staff, day, social=social)
        called = page.locator(".patient-banner-name")
        expect(called).to_have_text(SOCIAL_NAME if social else LONG_NAME)
        for view, (size, style) in VIEWS.items():
            page.set_viewport_size(size)
            evaluate_js(page, ENLARGE_JS, style)
            assert_who_and_allergy_together(page)
            # The clinic's name gives way, the way to the other clinic does not.
            assert_seen(page.locator(".nav-switch-hint"))
            assert _no_overflow(page), view
            name = f"phone-banner-{'social' if social else 'one'}-{view}"
            _capture(page, renewal_artifact_root, name, full_page=False)
        _assert_toast_shows_with_both(page)
        evaluate_js(page, ENLARGE_JS, {})
        if social:
            return
        for width in (320, 375, 390):
            page.set_viewport_size({"width": width, "height": 640})
            _assert_two_line_banner(page, width)
        _assert_the_line_opens_every_allergy(page)
        # The list of clinics opens over the patient.
        switch = page.locator(".nav-switch-summary")
        switch.click()
        assert_seen(page.locator(".nav-switch-list a"))
        switch.click()
        # Only the cross shows, and it still says what it does.
        cross = page.get_by_role("button", name=gettext("Close patient"), exact=True)
        expect(cross).to_be_visible()
        expect(cross.locator("span")).to_have_css("clip-path", "inset(50%)")
        assert _axe(page, base) == []
        # Paper is as narrow as a phone, and prints the allergy as large as a desk.
        page.set_viewport_size(DESK)
        assert evaluate_js(page, BANNER_JS)["flags"][0]["text"] == (
            "Alergias: Látex sintético; Dipirona sintética"
        )
        desk = _flag_sizes(page)
        page.emulate_media(media="print")
        page.set_viewport_size(PAPER)
        assert _flag_sizes(page) == desk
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
