"""Primitives suite: every workspace primitive in every state, from real CSS.

The showcase route is DEBUG-only and the supervised runtime serves with
``DEBUG = False``, so the suite first proves the route is absent from the real
server, then renders ``identity/showcase.html`` through Django's template
engine and fulfils it at the real origin. Every stylesheet, script and font
still arrives from the supervised server, so the captures show the bytes the
product ships. All content is synthetic; tracing stays off.
"""

from __future__ import annotations

import io
import itertools
import json
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import pytest
from apps.core.templatetags.components import COMPONENT_STATES
from django.template.loader import render_to_string
from django.utils.translation import gettext
from PIL import Image
from playwright.sync_api import expect

from renewal.browser._first_viewport import assert_reflows, assert_work_starts
from renewal.browser._navigation import click_to_navigate, goto_settled
from renewal.browser._page_wait import (
    await_autofocus,
    click_when_hittable,
    evaluate_js,
    wait_for_js,
)
from renewal.browser.engines import (
    focus_reveal,
    focuses_dialogs_and_scrollers,
    full_page_clip,
    full_page_screenshot,
    paints_offscreen_clips_like_the_viewport,
    scroll_width_includes_flex_end_padding,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        FloatRect,
        Locator,
        Page,
        Route,
    )

OK_STATUS = 200
FORBIDDEN_STATUS = 403
NOT_FOUND_STATUS = 404
SHOWCASE_PATH = "/__ui__/auth/"
PRIMITIVES = ("navigation", "field", "action", "status", "table", "panel")
STATES = ("default", "focus", "disabled", "loading", "error", "success")
# Design system v2: the component library, every one with every SC-8 state.
COMPONENTS = (
    "dialog",
    "drawer",
    "combobox",
    "datetime",
    "resource_grid",
    "command_palette",
    "patient_banner",
    "toast",
    "tabs",
    "segmented",
    "editor",
    "provenance",
    "citation",
    "diff",
    "document_viewer",
    "chart",
)
SC8_STATES = tuple(state.key for state in COMPONENT_STATES)
THEMES = ("light", "dark")
DENSITIES = ("comfortable", "compact")
MATRIX_VIEWPORTS = {"1280": (1280, 900), "375": (375, 812), "320": (320, 640)}
AXE_URL = "/static/vendor/axe/axe.min.js"
NON_INTERACTIVE = frozenset({"provenance"})
VIEWPORTS = {
    "mobile-375": (375, 812),
    "tablet-768": (768, 1024),
    "desktop-1280": (1280, 800),
}
REFLOW_VIEWPORTS = {"reflow-320": (320, 640), "zoom-200-proxy-640": (640, 800)}
NAVY = "rgb(15, 45, 58)"
CYAN = "rgb(0, 229, 208)"
# Every surface is navy in the dark theme, so every ring is cyan there.
DARK_RING = CYAN
MIN_RING_PX = 2.0
MIN_CONTRAST = 4.5
MIN_LARGE_CONTRAST = 3.0
MAX_TAB_STOPS = 2000

OVERFLOW_JS = """(root, flexEndPadding = false) => {
  // Named scroll regions scroll horizontally by design: only the container's
  // own overflow is allowed. Everything inside it is still checked, so a
  // clipped label inside a scrolling tab list or table still fails.
  const scrollRegions = '.table-scroll, .resource-grid-scroll, .tabs-list,'
    + ' .docviewer-canvas, .combobox-listbox';
  const bad = [];
  for (const el of root.querySelectorAll('*')) {
    if (el.tagName === 'INPUT') continue;
    // Visually hidden text is clipped to 1px on purpose.
    if (el.closest('.visually-hidden')) continue;
    // SVG elements have no CSS content box; <text> reports its glyph run.
    if (el instanceof SVGElement) continue;
    if (el.clientWidth === 0) continue;
    const cs = getComputedStyle(el);
    const overflowX = cs.overflowX;
    if (el.matches(scrollRegions) && (overflowX === 'auto' || overflowX === 'scroll')) {
      continue;
    }
    // Firefox adds a flex/grid box's end padding to scrollWidth once content
    // passes the content box; measure to the padding edge, as Chromium does
    // (engines.scroll_width_includes_flex_end_padding).
    const endPadding = flexEndPadding && /flex|grid/.test(cs.display)
      ? parseFloat(cs.paddingRight) : 0;
    if (el.scrollWidth - endPadding > el.clientWidth + 1) {
      bad.push(el.tagName + '.' + el.className + ' ' +
        el.scrollWidth + '>' + el.clientWidth);
    }
  }
  return bad;
}"""

CONTRAST_JS = """(root) => {
  const parse = (value) => {
    const m = value.match(/rgba?\\(([^)]+)\\)/);
    if (!m) return null;
    const p = m[1].split(',').map((s) => parseFloat(s));
    return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1};
  };
  const lin = (c) => {
    c /= 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  const lum = (c) => 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
  const background = (el) => {
    let node = el;
    while (node && node !== document.documentElement) {
      const bg = parse(getComputedStyle(node).backgroundColor);
      if (bg && bg.a >= 0.99) return bg;
      node = node.parentElement;
    }
    return parse(getComputedStyle(document.body).backgroundColor);
  };
  const rows = [];
  for (const el of root.querySelectorAll('*')) {
    const text = Array.from(el.childNodes)
      .filter((n) => n.nodeType === Node.TEXT_NODE)
      .map((n) => n.textContent.trim()).join('');
    if (!text) continue;
    if (el.closest('[disabled], [aria-disabled="true"]')) continue;
    if (el.matches('input')) continue;
    if (el.disabled) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const fg = parse(cs.color);
    const bg = background(el);
    if (!fg || !bg) continue;
    const l1 = lum(fg), l2 = lum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(cs.fontSize);
    const weight = parseInt(cs.fontWeight, 10);
    const large = size >= 24 || (size >= 18.66 && weight >= 700);
    rows.push({text: text.slice(0, 40), ratio: Math.round(ratio * 100) / 100, large,
               fg: cs.color, bg: `rgb(${bg.r}, ${bg.g}, ${bg.b})`});
  }
  return rows;
}"""

STATUS_JS = """(status) => {
  const cs = getComputedStyle(status);
  const rect = status.getBoundingClientRect();
  return {
    text: (status.textContent || '').trim().slice(0, 40),
    visibility: cs.visibility,
    display: cs.display,
    opacity: cs.opacity,
    width: rect.width,
    height: rect.height,
  };
}"""

SCROLL_SETTLED_JS = """() => {
  // Wait until the scroll position has held three frames with the focused
  // control at least partly on screen, or thirty frames without it: the
  // engine is not going to scroll further, and the reveal check below fails
  // with the control's geometry.
  const position = scrollX + ',' + scrollY;
  window.__scrollHeld = window.__scrollAt === position
    ? (window.__scrollHeld || 0) + 1 : 0;
  window.__scrollAt = position;
  const el = document.activeElement;
  let onScreen = true;
  if (el && el !== document.body) {
    const rect = el.getBoundingClientRect();
    onScreen = rect.bottom > 0 && rect.top < window.innerHeight;
  }
  return window.__scrollHeld >= (onScreen ? 3 : 30);
}"""
FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const cs = getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  const classes = typeof el.className === 'string' && el.className
    ? '.' + el.className.split(' ').join('.') : '';
  const label = (el.id ? '#' + el.id : el.tagName.toLowerCase()) + classes;
  return {
    label,
    text: (el.textContent || el.value || '').trim().slice(0, 40),
    focusVisible: el.matches(':focus-visible'),
    outlineStyle: cs.outlineStyle,
    outlineWidth: cs.outlineWidth,
    outlineColor: cs.outlineColor,
    inNav: Boolean(el.closest('.nav')),
    disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true',
    within: rect.top >= -1 && rect.left >= -1 &&
      rect.bottom <= window.innerHeight + 1 && rect.right <= window.innerWidth + 1,
    centerWithin: rect.top + rect.height / 2 >= 0
      && rect.top + rect.height / 2 <= window.innerHeight
      && rect.left >= -1 && rect.right <= window.innerWidth + 1,
    tag: el.tagName,
    scroller: /auto|scroll/.test(cs.overflowX) || /auto|scroll/.test(cs.overflowY),
    textEntry: el.matches('textarea, [contenteditable], input:not([type=checkbox])'
      + ':not([type=radio]):not([type=button]):not([type=submit])'
      + ':not([type=reset]):not([type=range]):not([type=color]):not([type=file])'),
    visible: rect.bottom > 0 && rect.top < window.innerHeight
      && rect.left >= -1 && rect.right <= window.innerWidth + 1,
    rect: [rect.left, rect.top, rect.right, rect.bottom].map(Math.round),
    viewport: [window.innerWidth, window.innerHeight],
    primitive: (el.closest('[data-primitive]') || {}).dataset?.primitive || null,
    domIndex: Array.from(document.querySelectorAll('*')).indexOf(el),
  };
}"""

# Every visible interactive target in <main> is at least 44 x 44 CSS px. Only
# inline links inside running text (WCAG 2.5.8 inline exception) are exempt.
TARGETS_JS = """(minimum) => {
  const selector = 'main a[href], main button, main select, main textarea,'
    + ' main input:not([type=hidden]):not([type=radio]), main summary,'
    + ' main [role=tab], main [role=gridcell][tabindex], main .segmented-option,'
    + ' main .combobox-option, main .datetime-day';
  const small = [];
  let checked = 0;
  for (const el of document.querySelectorAll(selector)) {
    if (!el.checkVisibility({visibilityProperty: true})) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'inline' && el.closest('p, li')) continue;
    checked += 1;
    const rect = el.getBoundingClientRect();
    if (rect.width < minimum - 0.5 || rect.height < minimum - 0.5) {
      small.push([el.tagName + '.' + String(el.className).slice(0, 40),
        Math.round(rect.width * 100) / 100, Math.round(rect.height * 100) / 100,
        (el.closest('[data-primitive]') || {}).dataset?.primitive || null]);
    }
  }
  return {checked, small};
}"""
MIN_TARGET_PX = 44

TABBABLE_JS = """() => {
  const all = Array.from(document.querySelectorAll('*'));
  const selector = 'a[href], button, input, select, textarea, summary, [tabindex]';
  return Array.from(document.querySelectorAll(selector)).filter((el) => {
    if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true') {
      return false;
    }
    if (el.type === 'hidden') return false;
    if (el.tabIndex < 0) return false;
    // A radio group is one tab stop: its checked radio, else its first one.
    if (el.type === 'radio') {
      const group = Array.from(document.getElementsByName(el.name));
      const stop = group.find((radio) => radio.checked) || group[0];
      if (el !== stop) return false;
    }
    // Closed dialogs, hidden panels and collapsed popups are not in the order.
    return el.checkVisibility({visibilityProperty: true});
  }).map((el) => all.indexOf(el));
}"""


def _flex_end_padding(page: Page) -> bool:
    return scroll_width_includes_flex_end_padding(page.context)


def _px(value: str) -> float:
    match = re.match(r"([0-9.]+)px", value)
    return float(match.group(1)) if match else 0.0


@dataclass(frozen=True)
class Showcase:
    """Everything a primitives test needs: browser, origin, markup, outputs."""

    browser: Browser
    base_url: str
    html: str
    root: Path
    report: dict[str, Any]


@pytest.fixture(scope="session")
def showcase(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> Iterator[Showcase]:
    """Render the DEBUG-only showcase through Django's own template engine."""
    html = render_to_string("identity/showcase.html")
    assert "otpauth://" not in html
    assert "data:image/png" not in html
    browser = renewal_page.context.browser
    assert browser is not None
    root = renewal_artifact_root / "primitives"
    root.mkdir(mode=0o700, exist_ok=True)
    report: dict[str, Any] = {"schema_version": 1, "checks": []}
    yield Showcase(browser, renewal_base_url, html, root, report)
    destination = root / "primitives-report.json"
    destination.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")
    destination.chmod(0o600)


def _record(report: dict[str, Any], **entry: Any) -> None:  # noqa: ANN401
    checks = report["checks"]
    assert isinstance(checks, list)
    checks.append(entry)


def _save(page: Page, destination: Path, *, full_page: bool) -> str:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if full_page:
        # Sectioned past the engines' 32767 device-pixel screenshot limit.
        return ", ".join(str(p) for p in full_page_screenshot(page, destination))
    destination.write_bytes(page.screenshot())
    destination.chmod(0o600)
    return str(destination)


def _open_showcase(
    showcase: Showcase,
    viewport: tuple[int, int],
    *,
    forced_colors: Literal["active", "none"] | None = None,
    reduced_motion: Literal["reduce", "no-preference"] | None = None,
    preferences: tuple[str, str] = ("light", "comfortable"),
) -> tuple[BrowserContext, Page]:
    theme, density = preferences
    context = showcase.browser.new_context(
        viewport={"width": viewport[0], "height": viewport[1]},
        forced_colors=forced_colors,
        reduced_motion=reduced_motion,
    )
    # The shell renders data-theme/data-density on <html> server-side for a
    # signed-in user; serve them the same way so the first paint is final.
    body = _with_preferences(showcase.html, theme, density)

    def fulfil(route: Route) -> None:
        route.fulfill(
            status=OK_STATUS,
            content_type="text/html; charset=utf-8",
            body=body,
        )

    context.route(f"{showcase.base_url}{SHOWCASE_PATH}", fulfil)
    page = context.new_page()
    page.set_default_timeout(20_000)
    with page.expect_response(f"{showcase.base_url}/static/css/clinic-os.css") as css:
        goto_settled(page, f"{showcase.base_url}{SHOWCASE_PATH}", wait_until="load")
    assert css.value.status == OK_STATUS
    # The served stylesheet painted the page: brand tokens resolve even when
    # forced colors replace the rendered colors.
    teal = page.evaluate(
        "getComputedStyle(document.documentElement)"
        ".getPropertyValue('--brand-teal-deep').trim()"
    )
    assert teal == "#007a87"
    if forced_colors != "active":
        button_color = page.evaluate(
            "getComputedStyle(document.querySelector('.actions button'))"
            ".backgroundColor"
        )
        assert button_color == (
            "rgb(0, 122, 135)" if theme == "light" else "rgb(92, 200, 211)"
        )
        background = page.evaluate("getComputedStyle(document.body).backgroundColor")
        assert background == (
            "rgb(241, 245, 247)" if theme == "light" else "rgb(12, 24, 30)"
        )
    return context, page


def _with_preferences(html: str, theme: str, density: str) -> str:
    """Add the <html> attributes base.html renders from UserPreference."""
    assert theme in THEMES
    assert density in DENSITIES
    opening = re.search(r"<html [^>]*>", html)
    assert opening is not None
    attributes = f' data-theme="{theme}" data-density="{density}">'
    return html.replace(opening.group(0), opening.group(0)[:-1] + attributes, 1)


def test_showcase_is_absent_from_the_served_runtime_and_css_is_served(
    renewal_page: Page,
    renewal_owner: dict[str, str],
    showcase: Showcase,
) -> None:
    # Anonymous: the tenant middleware fails closed before URL resolution.
    anonymous = renewal_page.request.get(f"{showcase.base_url}{SHOWCASE_PATH}")
    assert anonymous.status == FORBIDDEN_STATUS
    # Signed in: the production resolver has no showcase route at all.
    goto_settled(renewal_page, f"{showcase.base_url}/auth/login/", wait_until="load")
    await_autofocus(renewal_page.locator("#id_username"))
    renewal_page.fill("#id_username", renewal_owner["username"])
    renewal_page.fill("#id_password", renewal_owner["password"])
    click_to_navigate(renewal_page.locator("button[type=submit]"), wait_until="load")
    assert any(
        cookie["name"] == "sessionid" for cookie in renewal_page.context.cookies()
    )
    absent = renewal_page.request.get(f"{showcase.base_url}{SHOWCASE_PATH}")
    assert absent.status == NOT_FOUND_STATUS
    css = renewal_page.request.get(f"{showcase.base_url}/static/css/clinic-os.css")
    assert css.status == OK_STATUS
    body = css.text()
    assert "--color-primary: var(--brand-teal-deep)" in body
    assert "--color-focus-on-dark: var(--brand-cyan)" in body
    _record(
        showcase.report,
        assertion="showcase 403 anonymous and 404 signed in on the DEBUG=False"
        " runtime; clinic-os.css served with the brand tokens",
        anonymous_status=anonymous.status,
        signed_in_status=absent.status,
        css_status=css.status,
    )


@pytest.mark.parametrize("viewport", sorted(VIEWPORTS))
def test_every_primitive_state_renders_without_overflow_or_low_contrast(
    viewport: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, VIEWPORTS[viewport])
    try:
        scroll_width = page.evaluate("document.scrollingElement.scrollWidth")
        inner_width = page.evaluate("window.innerWidth")
        assert scroll_width <= inner_width
        full = _save(page, showcase.root / viewport / "full-page.png", full_page=True)
        captures: dict[str, str] = {}
        worst: dict[str, float] = {}
        for primitive in PRIMITIVES:
            for state in STATES:
                block = page.locator(
                    f'[data-primitive="{primitive}"][data-state="{state}"]'
                )
                assert block.count() == 1, (primitive, state)
                block.scroll_into_view_if_needed()
                assert block.is_visible()
                heading = block.locator("h3").inner_text().strip().lower()
                assert heading == gettext(state.capitalize()).lower()
                overflow = block.evaluate(OVERFLOW_JS, _flex_end_padding(page))
                assert overflow == [], (viewport, primitive, state, overflow)
                rows = block.evaluate(CONTRAST_JS)
                assert rows, (primitive, state)
                for row in rows:
                    floor = MIN_LARGE_CONTRAST if row["large"] else MIN_CONTRAST
                    assert row["ratio"] >= floor, (viewport, primitive, state, row)
                worst[f"{primitive}-{state}"] = min(row["ratio"] for row in rows)
                destination = showcase.root / viewport / f"{primitive}-{state}.png"
                destination.write_bytes(block.screenshot())
                destination.chmod(0o600)
                captures[f"{primitive}-{state}"] = str(destination)
        assert len(captures) == len(PRIMITIVES) * len(STATES)
        _record(
            showcase.report,
            assertion="36 primitive states visible, unclipped, contrast >= AA",
            viewport=viewport,
            full_page=full,
            captures=captures,
            lowest_contrast=worst,
            page_scroll_width=scroll_width,
            inner_width=inner_width,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", sorted(VIEWPORTS))
def test_every_loading_state_shows_its_status_message(
    viewport: str,
    showcase: Showcase,
) -> None:
    # Under the strict CSP htmx no longer injects its indicator <style>
    # (includeIndicatorStyles: false); the stylesheet hides indicators and the
    # busy container alone must reveal the message.
    context, page = _open_showcase(showcase, VIEWPORTS[viewport])
    try:
        assert page.evaluate("document.querySelectorAll('style').length") == 0
        readings: dict[str, dict[str, Any]] = {}
        for primitive in PRIMITIVES:
            block = page.locator(
                f'[data-primitive="{primitive}"][data-state="loading"]'
            )
            block.scroll_into_view_if_needed()
            status = block.locator('[role="status"]').first
            assert status.count() == 1, primitive
            assert status.is_visible(), primitive
            reading = status.evaluate(STATUS_JS)
            assert reading["text"], (primitive, reading)
            assert reading["visibility"] == "visible", (primitive, reading)
            assert reading["display"] != "none", (primitive, reading)
            assert float(reading["opacity"]) == 1.0, (primitive, reading)
            assert reading["width"] > 0, (primitive, reading)
            assert reading["height"] > 0, (primitive, reading)
            readings[primitive] = reading
        _record(
            showcase.report,
            assertion="every loading block's role=status message is rendered visible"
            " (visibility, display, opacity, box, text) with no inline indicator"
            " style injected by htmx",
            viewport=viewport,
            statuses=readings,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", sorted(REFLOW_VIEWPORTS))
def test_reflow_keeps_one_column_without_horizontal_scroll(
    viewport: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, REFLOW_VIEWPORTS[viewport])
    try:
        scroll_width = page.evaluate("document.scrollingElement.scrollWidth")
        inner_width = page.evaluate("window.innerWidth")
        assert scroll_width <= inner_width
        columns = page.evaluate(
            "getComputedStyle(document.querySelector('#field .spec-grid'))"
            ".gridTemplateColumns.split(' ').length"
        )
        assert columns == 1
        overflow = page.evaluate(
            f"(root) => ({OVERFLOW_JS})(root, {str(_flex_end_padding(page)).lower()})",
            page.locator("main").element_handle(),
        )
        assert overflow == []
        full = _save(page, showcase.root / viewport / "full-page.png", full_page=True)
        _record(
            showcase.report,
            assertion="single column, no page overflow at reflow width",
            viewport=viewport,
            grid_columns=columns,
            page_scroll_width=scroll_width,
            full_page=full,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", ["mobile-375", "desktop-1280"])
def test_keyboard_reaches_every_control_with_a_visible_unobscured_ring(
    viewport: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, VIEWPORTS[viewport])
    try:
        tabbable = set(page.evaluate(TABBABLE_JS))
        expected = len(tabbable)
        assert expected > 0
        stops: list[dict[str, Any]] = []
        captured: dict[str, str] = {}
        seen_first = False
        for _ in range(MAX_TAB_STOPS):
            page.keyboard.press("Tab")
            # WebKit scrolls to a focused control asynchronously, sometimes
            # many frames after the key press: measure once the control is on
            # screen and the scroll has settled (already final elsewhere).
            wait_for_js(page, SCROLL_SETTLED_JS)
            info = page.evaluate(FOCUS_JS)
            if info is None:
                # Focus left the document: the end of the tab sequence.
                break
            if stops and info["domIndex"] == stops[-1]["domIndex"]:
                # Headless Firefox keeps focus on the last control instead of
                # leaving the document (engines.py, Tab past the end). An early
                # stop still fails the tab-stop count below.
                break
            if stops and info["label"] == stops[0]["label"] and seen_first:
                break
            seen_first = True
            assert info["focusVisible"], info
            assert info["outlineStyle"] == "solid", info
            assert _px(info["outlineWidth"]) >= MIN_RING_PX, info
            assert info["outlineColor"] == (CYAN if info["inNav"] else NAVY), info
            assert not info["disabled"], info
            # What the engine scrolls into view on Tab (engines.focus_reveal):
            # the whole box, at least part of the control (WCAG 2.4.11
            # minimum), or nothing; never clipped sideways.
            reveal = focus_reveal(page.context, text_entry=info["textEntry"])
            if reveal == "none":
                # Firefox can leave the focused control off screen: bring it to
                # view as a user would and require its whole box on screen.
                page.evaluate(
                    "document.activeElement.scrollIntoView("
                    "{block: 'nearest', inline: 'nearest'})"
                )
                wait_for_js(page, SCROLL_SETTLED_JS)
                info = page.evaluate(FOCUS_JS)
            key = "visible" if reveal == "visible" else "within"
            assert info[key], json.dumps(info)
            if stops:
                assert info["domIndex"] > stops[-1]["domIndex"], (stops[-1], info)
            stops.append(info)
            primitive = info["primitive"]
            if primitive and primitive not in captured:
                captured[primitive] = _save(
                    page,
                    showcase.root / "keyboard" / viewport / f"{primitive}-focus.png",
                    full_page=False,
                )
        if focuses_dialogs_and_scrollers(page.context):
            # Firefox and WebKit also stop on <dialog> elements or scroll
            # containers (engines.focuses_dialogs_and_scrollers): every counted
            # control is still reached in DOM order, and nothing else is.
            visited = {stop["domIndex"] for stop in stops}
            assert tabbable <= visited, sorted(tabbable - visited)
            extra = [stop for stop in stops if stop["domIndex"] not in tabbable]
            assert all(stop["tag"] == "DIALOG" or stop["scroller"] for stop in extra), [
                json.dumps(stop) for stop in extra if stop["tag"] != "DIALOG"
            ]
        else:
            assert len(stops) == expected, (len(stops), expected)
        assert set(captured) == set(PRIMITIVES) | (set(COMPONENTS) - NON_INTERACTIVE)
        _record(
            showcase.report,
            assertion="tab order = DOM order; every stop focus-visible, ring >= 2px,"
            " brand ring color, unobscured, no disabled stop",
            viewport=viewport,
            tab_stops=len(stops),
            tabbable_elements=expected,
            captures=captured,
            first_stop=stops[0]["label"],
            last_stop=stops[-1]["label"],
        )
    finally:
        context.close()


def test_error_summary_is_focusable_and_links_move_focus_to_invalid_fields(
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, VIEWPORTS["mobile-375"])
    try:
        summary = page.locator("#stress-summary")
        assert summary.get_attribute("role") == "alert"
        assert summary.get_attribute("tabindex") == "-1"
        page.keyboard.press("Tab")
        summary.focus()
        info = page.evaluate(FOCUS_JS)
        assert info is not None
        assert info["label"].startswith("#stress-summary")
        assert info["outlineStyle"] == "solid"
        assert _px(info["outlineWidth"]) >= MIN_RING_PX
        capture = _save(
            page, showcase.root / "failure" / "error-summary-focus.png", full_page=False
        )
        links = summary.locator("a")
        targets: list[str] = []
        for index in range(links.count()):
            link = links.nth(index)
            target = (link.get_attribute("href") or "").lstrip("#")
            assert target
            link.click()
            active = page.evaluate("document.activeElement.id")
            assert active == target
            field = page.locator(f"#{target}")
            assert field.get_attribute("aria-invalid") == "true"
            described = field.get_attribute("aria-describedby") or ""
            message = page.locator(f"#{described}").inner_text().strip()
            assert message
            targets.append(target)
        assert len(targets) == 3
        _record(
            showcase.report,
            assertion="error summary focusable with ring; each link focuses its"
            " aria-invalid field whose aria-describedby names the fix",
            capture=capture,
            targets=targets,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", ["reflow-320", "mobile-375", "desktop-1280"])
def test_long_labels_wrap_instead_of_clipping(
    viewport: str,
    showcase: Showcase,
) -> None:
    size = {**VIEWPORTS, **REFLOW_VIEWPORTS}[viewport]
    context, page = _open_showcase(showcase, size)
    try:
        block = page.locator('[data-stress="long-labels"]')
        block.scroll_into_view_if_needed()
        overflow = block.evaluate(OVERFLOW_JS, _flex_end_padding(page))
        assert overflow == [], overflow
        assert page.evaluate("document.scrollingElement.scrollWidth") <= size[0]
        metrics = block.evaluate(
            """(root) => {
              const button = root.querySelector('button');
              const label = root.querySelector('label');
              const nav = root.querySelector('.nav');
              const region = root.querySelector('.table-scroll');
              const badge = root.querySelector('.badge');
              const lines = (el) => Math.round(el.getBoundingClientRect().height /
                parseFloat(getComputedStyle(el).lineHeight));
              return {
                buttonLines: lines(button),
                buttonClipped: button.scrollHeight > button.clientHeight + 1,
                labelClipped: label.scrollWidth > label.clientWidth + 1,
                navClipped: nav.scrollWidth > nav.clientWidth + 1,
                badgeClipped: badge.scrollWidth > badge.clientWidth + 1,
                regionScrolls: region.scrollWidth > region.clientWidth,
                regionFocusable: region.tabIndex === 0 &&
                  region.getAttribute('role') === 'region',
                regionLabelled: Boolean(document.getElementById(
                  region.getAttribute('aria-labelledby') || '')),
              };
            }"""
        )
        assert not metrics["buttonClipped"]
        assert not metrics["labelClipped"]
        assert not metrics["navClipped"]
        assert not metrics["badgeClipped"]
        assert metrics["regionFocusable"]
        assert metrics["regionLabelled"]
        destination = showcase.root / "failure" / f"long-labels-{viewport}.png"
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        destination.write_bytes(block.screenshot())
        destination.chmod(0o600)
        _record(
            showcase.report,
            assertion="long labels wrap; nothing clips; unbroken table value scrolls"
            " inside a labelled focusable region instead of the page",
            viewport=viewport,
            capture=str(destination),
            metrics=metrics,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", ["mobile-375", "desktop-1280"])
def test_forced_colors_keeps_controls_focus_and_status_visible(
    viewport: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(
        showcase, VIEWPORTS[viewport], forced_colors="active"
    )
    try:
        assert page.evaluate("matchMedia('(forced-colors: active)').matches")
        borders = page.evaluate(
            """() => {
              const selectors = [
                '[data-primitive="field"][data-state="default"] input',
                '[data-primitive="action"][data-state="default"] button',
                '[data-primitive="action"][data-state="disabled"] button',
                '[data-primitive="status"][data-state="default"] .badge',
                '[data-primitive="status"][data-state="error"] .feedback',
                '[data-primitive="table"][data-state="loading"] .skeleton',
                '[data-primitive="panel"][data-state="default"] .panel',
                '[data-primitive="navigation"][data-state="error"] .nav-badge',
              ];
              return selectors.map((s) => {
                const el = document.querySelector(s);
                const cs = getComputedStyle(el);
                return {selector: s, style: cs.borderTopStyle, width: cs.borderTopWidth,
                        color: cs.color, background: cs.backgroundColor};
              });
            }"""
        )
        for row in borders:
            assert row["style"] != "none", row
            assert _px(row["width"]) >= 1.0, row
        enabled = borders[1]["color"]
        disabled = borders[2]["color"]
        assert enabled != disabled, (enabled, disabled)
        current = page.evaluate(
            "getComputedStyle(document.querySelector('.nav-link[aria-current=\"page\"]'))"
            ".textDecorationLine"
        )
        assert "underline" in current
        nav_colors = page.evaluate(
            """() => {
              const link = document.querySelector('.nav-link');
              return {text: getComputedStyle(link).color,
                      surface: getComputedStyle(link.closest('.nav')).backgroundColor};
            }"""
        )
        assert nav_colors["text"] != nav_colors["surface"]
        page.locator('[data-primitive="action"][data-state="focus"] button').focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        info = page.evaluate(FOCUS_JS)
        assert info is not None
        assert info["outlineStyle"] == "solid"
        assert _px(info["outlineWidth"]) >= MIN_RING_PX
        capture = _save(
            page,
            showcase.root / "failure" / f"forced-colors-{viewport}.png",
            full_page=True,
        )
        _record(
            showcase.report,
            assertion="forced colors: borders on every control and surface, current"
            " item underlined, disabled distinguishable, focus ring solid",
            viewport=viewport,
            capture=capture,
            borders=borders,
            focus=info,
        )
    finally:
        context.close()


def test_reduced_motion_removes_transitions_and_the_press_transform(
    showcase: Showcase,
) -> None:
    selector = '[data-primitive="action"][data-state="focus"] button'
    context, page = _open_showcase(showcase, VIEWPORTS["desktop-1280"])
    try:
        button = page.locator(selector)
        button.scroll_into_view_if_needed()
        box = button.bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        wait_for_js(
            page,
            "(s) => getComputedStyle(document.querySelector(s)).transform"
            " === 'matrix(1, 0, 0, 1, 0, 1)'",
            arg=selector,
            timeout=2_000,
        )
        # Read the property itself: a serialized CSSStyleDeclaration only has
        # named properties on Chromium.
        pressed = page.evaluate(
            f"getComputedStyle(document.querySelector('{selector}')).transitionDuration"
        )
        page.mouse.up()
        assert pressed.startswith("0.12s")
    finally:
        context.close()
    context, page = _open_showcase(
        showcase, VIEWPORTS["desktop-1280"], reduced_motion="reduce"
    )
    try:
        assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
        durations = page.evaluate(
            """() => ['button', 'input', '.nav-link', '.panel'].map((s) =>
              [s, getComputedStyle(document.querySelector(s)).transitionDuration])"""
        )
        for selector_name, duration in durations:
            assert duration == "0s", (selector_name, duration)
        button = page.locator(selector)
        button.scroll_into_view_if_needed()
        box = button.bounding_box()
        assert box is not None
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        pressed = page.evaluate(
            f"getComputedStyle(document.querySelector('{selector}')).transform"
        )
        capture = _save(
            page,
            showcase.root / "failure" / "reduced-motion-press.png",
            full_page=False,
        )
        page.mouse.up()
        assert pressed == "none"
        assert (
            page.evaluate(
                "getComputedStyle(document.querySelector('.skeleton')).animationName"
            )
            == "none"
        )
        _record(
            showcase.report,
            assertion="reduced motion: 0s transitions, no press transform, no"
            " animation; default motion shows the 1px press and 120ms transition",
            capture=capture,
            durations=durations,
        )
    finally:
        context.close()


# --------------------------------------------------------------------------
# Design system v2: component library matrix, axe, themes, density, behavior
# --------------------------------------------------------------------------

TEXT_OVERLAP_JS = """(root) => {
  const boxes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.textContent.trim()) continue;
    const el = node.parentElement;
    if (el.closest('.visually-hidden, [hidden], svg, .nav-wordmark')) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    for (const rect of range.getClientRects()) {
      if (rect.width < 1 || rect.height < 1) continue;
      boxes.push({el, rect, text: node.textContent.trim().slice(0, 30)});
    }
  }
  const clip = (el) => {
    let out = {left: -Infinity, top: -Infinity, right: Infinity, bottom: Infinity};
    for (let a = el.parentElement; a; a = a.parentElement) {
      const o = getComputedStyle(a);
      if (o.overflowX !== 'visible' || o.overflowY !== 'visible') {
        const r = a.getBoundingClientRect();
        out = {left: Math.max(out.left, r.left), top: Math.max(out.top, r.top),
               right: Math.min(out.right, r.right),
               bottom: Math.min(out.bottom, r.bottom)};
      }
    }
    return out;
  };
  const visible = boxes.map((b) => {
    const c = clip(b.el);
    const r = {left: Math.max(b.rect.left, c.left), top: Math.max(b.rect.top, c.top),
               right: Math.min(b.rect.right, c.right),
               bottom: Math.min(b.rect.bottom, c.bottom)};
    return {...b, r};
  }).filter((b) => b.r.right - b.r.left > 1 && b.r.bottom - b.r.top > 1);
  const overlaps = [];
  for (let i = 0; i < visible.length; i++) {
    for (let j = i + 1; j < visible.length; j++) {
      const a = visible[i], b = visible[j];
      if (a.el === b.el || a.el.contains(b.el) || b.el.contains(a.el)) continue;
      const w = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
      const h = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
      if (w > 2 && h > 2) overlaps.push([a.text, b.text, Math.round(w), Math.round(h)]);
    }
  }
  return overlaps.slice(0, 10);
}"""

AXE_RUN_JS = """async () => {
  const result = await axe.run(document, {
    runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa',
      'wcag22aa', 'best-practice']},
    resultTypes: ['violations'],
  });
  return result.violations.map((v) => ({
    id: v.id, impact: v.impact, help: v.help,
    nodes: v.nodes.slice(0, 5).map((n) => n.target.join(' ')),
    count: v.nodes.length,
  }));
}"""


BLOCK_RECT_JS = """(element) => {
  const rect = element.getBoundingClientRect();
  return [rect.left + scrollX, rect.top + scrollY, rect.right + scrollX,
    rect.bottom + scrollY];
}"""
PAGE_SIZE_JS = """() => [document.documentElement.scrollWidth,
  document.documentElement.scrollHeight]"""
SCROLL_TO_JS = """(top) => {
  window.scrollTo({top, left: 0, behavior: 'instant'});
  return [scrollX, scrollY];
}"""
# One document strip per capture: about nine 900px screens, far below the
# engines' 32767 device-pixel limit at device scale factor 1.
STRIP_PX = 8100


class _BlockCapture:
    """Screenshot each block, cropped from a capture that shows it whole.

    ``block.screenshot()`` scrolls, waits for two stable frames and captures
    once per block. WebKit's capture is CPU-bound (engines.py, Screenshot
    cost), so 273 of them per matrix case outran the runner's pytest bound on
    the hosted runner. Blocks are cropped from full-page strips of
    ``STRIP_PX``, or on Firefox from the viewport scrolled to the block
    (engines.paints_offscreen_clips_like_the_viewport). A block that does not
    fit keeps ``block.screenshot()``.
    """

    def __init__(self, page: Page) -> None:
        size = page.viewport_size
        assert size is not None
        self._page = page
        self._strips = paints_offscreen_clips_like_the_viewport(page.context)
        self._page_width, self._page_height = evaluate_js(page, PAGE_SIZE_JS)
        self._span = STRIP_PX if self._strips else size["height"]
        self._width = self._page_width if self._strips else size["width"]
        self._shot: Image.Image | None = None
        self._x = 0.0
        self._top = 0.0
        self._bottom = 0.0

    def png(self, block: Locator) -> bytes:
        left, top, right, bottom = evaluate_js(block, BLOCK_RECT_JS)
        first, last = math.floor(top), math.ceil(bottom)
        if last - first > self._span or left < 0 or right > self._page_width:
            return block.screenshot()
        if self._shot is None or not self._top <= first <= last <= self._bottom:
            self._capture(first)
        assert self._shot is not None
        scale = self._shot.width / self._width
        crop = self._shot.crop(
            (
                math.floor((left - self._x) * scale),
                math.floor((top - self._top) * scale),
                math.ceil((right - self._x) * scale),
                math.ceil((bottom - self._top) * scale),
            )
        )
        png = io.BytesIO()
        crop.save(png, format="PNG")
        return png.getvalue()

    def _capture(self, first: int) -> None:
        if self._strips:
            height = min(self._span, self._page_height - first)
            clip: FloatRect = {
                "x": 0,
                "y": first,
                "width": self._page_width,
                "height": height,
            }
            raw = full_page_clip(self._page, clip)
            self._x, self._top, self._bottom = 0.0, first, first + height
        else:
            self._x, self._top = evaluate_js(self._page, SCROLL_TO_JS, first)
            raw = self._page.screenshot()
            self._bottom = self._top + self._span
        self._shot = Image.open(io.BytesIO(raw))


def _write_json(destination: Path, payload: object) -> str:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n")
    destination.chmod(0o600)
    return str(destination)


@pytest.mark.parametrize("viewport", sorted(MATRIX_VIEWPORTS))
@pytest.mark.parametrize("density", DENSITIES)
@pytest.mark.parametrize("theme", THEMES)
def test_every_component_state_in_every_theme_density_and_width(
    theme: str,
    density: str,
    viewport: str,
    showcase: Showcase,
) -> None:
    size = MATRIX_VIEWPORTS[viewport]
    context, page = _open_showcase(showcase, size, preferences=(theme, density))
    try:
        assert page.evaluate("document.scrollingElement.scrollWidth") <= size[0]
        folder = showcase.root / "matrix" / f"{theme}-{density}-{viewport}"
        capture = _BlockCapture(page)
        captures = 0
        worst: dict[str, float] = {}
        for name in (*COMPONENTS, *PRIMITIVES):
            for state in SC8_STATES:
                block = page.locator(f'[data-primitive="{name}"][data-state="{state}"]')
                assert block.count() == 1, (name, state)
                assert block.is_visible(), (name, state)
                overflow = block.evaluate(OVERFLOW_JS, _flex_end_padding(page))
                assert overflow == [], (theme, density, viewport, name, state, overflow)
                rows = block.evaluate(CONTRAST_JS)
                assert rows, (name, state)
                for row in rows:
                    floor = MIN_LARGE_CONTRAST if row["large"] else MIN_CONTRAST
                    assert row["ratio"] >= floor, (
                        theme,
                        density,
                        viewport,
                        name,
                        state,
                        row,
                    )
                worst[f"{name}-{state}"] = min(row["ratio"] for row in rows)
                destination = folder / f"{name}-{state}.png"
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                destination.write_bytes(capture.png(block))
                destination.chmod(0o600)
                captures += 1
        assert captures == (len(COMPONENTS) + len(PRIMITIVES)) * len(SC8_STATES)
        targets = page.evaluate(TARGETS_JS, MIN_TARGET_PX)
        assert targets["checked"] > 0
        assert targets["small"] == [], (theme, density, viewport, targets["small"][:8])
        _record(
            showcase.report,
            assertion="every component x SC-8 state visible, unclipped, contrast >= AA",
            preferences=(theme, density),
            viewport=viewport,
            captures=captures,
            targets_checked=targets["checked"],
            folder=str(folder),
            lowest_contrast=min(worst.values()),
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", sorted(MATRIX_VIEWPORTS))
@pytest.mark.parametrize("density", DENSITIES)
@pytest.mark.parametrize("theme", THEMES)
def test_axe_finds_no_serious_or_critical_violation(
    theme: str,
    density: str,
    viewport: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(
        showcase, MATRIX_VIEWPORTS[viewport], preferences=(theme, density)
    )
    try:
        with page.expect_response(f"{showcase.base_url}{AXE_URL}") as axe_response:
            page.add_script_tag(url=f"{showcase.base_url}{AXE_URL}")
        assert axe_response.value.status == OK_STATUS
        violations = page.evaluate(AXE_RUN_JS)
        report = _write_json(
            showcase.root / "axe" / f"{theme}-{density}-{viewport}.json", violations
        )
        # Plan item 12 acceptance: zero violations of any impact on the showcase.
        assert violations == [], [
            (v["id"], v["impact"], v["nodes"]) for v in violations
        ]
        _record(
            showcase.report,
            assertion="axe-core 4.13.0 (wcag2a/aa, wcag21a/aa, wcag22aa,"
            " best-practice): 0 violations of any impact",
            preferences=(theme, density),
            viewport=viewport,
            axe_report=report,
        )
    finally:
        context.close()


@pytest.mark.parametrize("theme", THEMES)
def test_dark_and_compact_keep_rings_targets_and_tokens(
    theme: str,
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(
        showcase, MATRIX_VIEWPORTS["1280"], preferences=(theme, "compact")
    )
    try:
        ring = NAVY if theme == "light" else DARK_RING
        page.locator('[data-primitive="action"][data-state="focus"] button').focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        info = page.evaluate(FOCUS_JS)
        assert info is not None
        assert info["outlineColor"] == ring, info
        # Compact tightens cells but no target shrinks below 44 x 44 px.
        targets = page.evaluate(TARGETS_JS, MIN_TARGET_PX)
        assert targets["checked"] > 0
        assert targets["small"] == [], targets["small"][:5]
        padding = page.evaluate(
            "getComputedStyle(document.querySelector('.table td')).paddingTop"
        )
        assert padding == "4px"
        _record(
            showcase.report,
            assertion="compact density keeps every target >= 44px; focus ring is"
            " navy on paper and cyan on the navy dark theme",
            theme=theme,
            ring=info["outlineColor"],
            targets_checked=targets["checked"],
            compact_cell_padding=padding,
        )
    finally:
        context.close()


@pytest.mark.parametrize("theme", THEMES)
def test_zoom_200_with_pt_br_strings_never_overlaps_text(
    theme: str,
    showcase: Showcase,
) -> None:
    context = showcase.browser.new_context(
        viewport={"width": 640, "height": 400},
        device_scale_factor=2,
        locale="pt-BR",
    )
    body = _with_preferences(showcase.html, theme, "comfortable")

    def fulfil(route: Route) -> None:
        route.fulfill(
            status=OK_STATUS,
            content_type="text/html; charset=utf-8",
            body=body,
        )

    context.route(f"{showcase.base_url}{SHOWCASE_PATH}", fulfil)
    page = context.new_page()
    try:
        goto_settled(page, f"{showcase.base_url}{SHOWCASE_PATH}", wait_until="load")
        assert page.evaluate("document.documentElement.dataset.theme") == theme
        assert page.evaluate("document.scrollingElement.scrollWidth") <= 640
        overlaps: dict[str, Any] = {}
        for spec in page.locator("[data-primitive]").all():
            found = spec.evaluate(TEXT_OVERLAP_JS)
            if found:
                name = spec.get_attribute("data-primitive")
                key = f"{name}-{spec.get_attribute('data-state')}"
                overlaps[key] = found
        assert overlaps == {}, overlaps
        capture = _save(
            page, showcase.root / "zoom-200" / f"{theme}-full-page.png", full_page=True
        )
        _record(
            showcase.report,
            assertion="200% zoom (640 CSS px at DPR 2) with pt-BR copy: no page"
            " overflow and no overlapping text in any specimen",
            theme=theme,
            capture=capture,
        )
    finally:
        context.close()


def test_forced_colors_and_reduced_motion_keep_component_states_visible(
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(
        showcase,
        MATRIX_VIEWPORTS["1280"],
        forced_colors="active",
        reduced_motion="reduce",
    )
    try:
        borders = page.evaluate(
            """() => ['.state-note', '.dialog', '.drawer', '.combobox-listbox',
                      '.resource-grid-scroll', '.toast', '.segmented-options',
                      '.editor',
                      '.provenance', '.citation', '.diff', '.docviewer', '.chart']
              .map((s) => { const el = document.querySelector(s);
                const cs = getComputedStyle(el);
                return [s, cs.borderTopStyle, cs.borderTopWidth]; })"""
        )
        for selector, style, width in borders:
            assert style != "none", selector
            assert _px(width) >= 1.0, selector
        checked = page.evaluate(
            "getComputedStyle(document.querySelector("
            "'.segmented-option:has(input:checked)')).borderTopWidth"
        )
        assert _px(checked) >= MIN_RING_PX
        durations = page.evaluate(
            """() => ['.toast', '.segmented-option', '.tab', '.citation',
                      '.resource-slot']
              .map((s) => getComputedStyle(document.querySelector(s))
                .transitionDuration)"""
        )
        assert set(durations) == {"0s"}
        page.locator('[data-primitive="tabs"][data-state="default"] .tab').first.focus()
        info = page.evaluate(FOCUS_JS)
        assert info is not None
        assert info["outlineStyle"] == "solid"
        for name in ("combobox", "datetime", "segmented", "tabs", "citation", "chart"):
            block = page.locator(f'[data-primitive="{name}"][data-state="focus"]')
            block.scroll_into_view_if_needed()
            _save(
                page,
                showcase.root / "forced-colors" / f"{name}-focus.png",
                full_page=False,
            )
        capture = _save(
            page, showcase.root / "forced-colors" / "full-page.png", full_page=True
        )
        _record(
            showcase.report,
            assertion="forced colors + reduced motion: component boundaries, checked"
            " segment and focus ring visible; every component transition 0s",
            capture=capture,
            durations=durations,
        )
    finally:
        context.close()


GRID_INDEX_JS = (
    "Array.from(document.querySelectorAll('#resource_grid-default [role=gridcell]'))"
    ".indexOf(document.activeElement)"
)


@pytest.fixture
def live_page(showcase: Showcase) -> Iterator[Page]:
    """Open the showcase at desktop width for one keyboard journey."""
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS["1280"])
    try:
        yield page
    finally:
        context.close()


def test_dialog_opens_modally_and_returns_focus(
    live_page: Page, showcase: Showcase
) -> None:
    opener = live_page.locator('[data-dialog-open="live-dialog"]')
    opener.focus()
    live_page.keyboard.press("Enter")
    dialog = live_page.locator("#live-dialog")
    expect(dialog).to_have_attribute("open", "")
    assert live_page.evaluate("document.activeElement.closest('#live-dialog') !== null")
    capture = _save(
        live_page, showcase.root / "behaviors" / "dialog-open.png", full_page=False
    )
    live_page.keyboard.press("Escape")
    expect(dialog).not_to_have_attribute("open", "")
    assert live_page.evaluate("document.activeElement.dataset.dialogOpen") == (
        "live-dialog"
    )
    _record(
        showcase.report,
        assertion="dialog: modal, Escape closes, focus returns",
        capture=capture,
    )


def test_drawer_is_non_modal_and_escape_returns_focus(
    live_page: Page, showcase: Showcase
) -> None:
    drawer = live_page.locator("#live-drawer")
    toggle = live_page.locator('[data-drawer-toggle="live-drawer"]')
    expect(drawer).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.focus()
    live_page.keyboard.press("Enter")
    expect(drawer).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    live_page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    assert live_page.evaluate("document.activeElement.dataset.drawerToggle") == (
        "live-drawer"
    )
    _record(showcase.report, assertion="drawer: toggle, Escape, focus return")


def test_combobox_filters_moves_and_chooses(
    live_page: Page, showcase: Showcase
) -> None:
    combo = live_page.locator("#live-combobox")
    listbox = live_page.locator("#live-combobox-listbox")
    combo.focus()
    live_page.keyboard.type("ans")
    expect(listbox).to_be_visible()
    expect(combo).to_have_attribute("aria-expanded", "true")
    expect(listbox.locator("[role=option]:visible")).to_have_count(1)
    expect(live_page.locator("#live-combobox-status")).to_have_text(
        gettext("1 result. Use the arrow keys to choose.")
    )
    live_page.keyboard.press("ArrowDown")
    expect(combo).to_have_attribute("aria-activedescendant", "live-combobox-opt-3")
    expect(live_page.locator("#live-combobox-opt-3")).to_have_attribute(
        "aria-selected", "true"
    )
    live_page.keyboard.press("Enter")
    choice = live_page.locator('input[name="live-combobox_choice"]')
    expect(combo).to_have_value("Anselmo Prado Sintético")
    expect(listbox).to_be_hidden()
    expect(choice).to_have_value("p3")
    # Clearing the text clears the submitted record too (never a stale p3).
    live_page.keyboard.press("Escape")
    expect(combo).to_have_value("")
    expect(choice).to_have_value("")
    expect(combo).not_to_have_attribute("aria-activedescendant", re.compile(".+"))
    # Choose again, then edit the text: the choice is dropped on the first key.
    live_page.keyboard.type("ans")
    live_page.keyboard.press("ArrowDown")
    live_page.keyboard.press("Enter")
    expect(choice).to_have_value("p3")
    live_page.keyboard.press("Backspace")
    expect(combo).to_have_value("Anselmo Prado Sintétic")
    expect(choice).to_have_value("")
    # A server-confirmed selection disappears as soon as the text changes.
    confirmed = live_page.locator('[data-primitive="combobox"][data-state="success"]')
    expect(confirmed.locator("[data-combobox-selection]")).to_be_visible()
    confirmed.locator("[role=combobox]").fill("Ana")
    expect(confirmed.locator("[data-combobox-selection]")).to_be_hidden()
    expect(confirmed.locator('input[name$="_choice"]')).to_have_value("")
    _record(
        showcase.report,
        assertion="combobox: filter, arrows, Enter, Escape; clearing or editing the"
        " text clears the submitted choice and the confirmation",
    )


def test_date_picker_moves_by_day_and_month_and_respects_bounds(
    live_page: Page, showcase: Showcase
) -> None:
    toggle = live_page.locator('[aria-controls="live-datetime-calendar"]')
    expect(toggle).to_be_visible()
    toggle.focus()
    live_page.keyboard.press("Enter")
    calendar = live_page.locator("#live-datetime-calendar")
    expect(calendar).to_be_visible()
    active_date = "document.activeElement.dataset.date"
    assert live_page.evaluate(active_date) == "2031-03-04"
    live_page.keyboard.press("ArrowLeft")
    live_page.keyboard.press("ArrowLeft")
    assert live_page.evaluate(active_date) == "2031-03-02"
    assert (
        live_page.evaluate("document.activeElement.getAttribute('aria-disabled')")
        == "true"
    )
    live_page.keyboard.press("Enter")
    expect(calendar).to_be_visible()
    for _ in range(3):
        live_page.keyboard.press("ArrowRight")
    live_page.keyboard.press("PageDown")
    assert live_page.evaluate(active_date) == "2031-04-05"
    capture = _save(
        live_page, showcase.root / "behaviors" / "calendar.png", full_page=False
    )
    live_page.keyboard.press("Enter")
    expect(live_page.locator("#live-datetime-date")).to_have_value("05/04/2031")
    expect(calendar).to_be_hidden()
    assert live_page.evaluate(
        "document.activeElement.hasAttribute('data-datetime-toggle')"
    )
    _record(
        showcase.report,
        assertion="date picker: arrows, PageDown, bounds, focus",
        capture=capture,
    )


def test_resource_grid_has_one_tab_stop_and_arrow_navigation(
    live_page: Page, showcase: Showcase
) -> None:
    grid = live_page.locator("#resource_grid-default")
    assert grid.locator('[role=gridcell][tabindex="0"]').count() == 1
    grid.locator("[role=gridcell]").first.focus()
    live_page.keyboard.press("ArrowRight")
    assert live_page.evaluate(GRID_INDEX_JS) == 1
    live_page.keyboard.press("ArrowDown")
    live_page.keyboard.press("End")
    assert live_page.evaluate(GRID_INDEX_JS) == 5
    assert grid.locator('[role=gridcell][tabindex="0"]').count() == 1
    _record(showcase.report, assertion="resource grid: roving tab stop and arrows")


def test_tabs_select_with_arrows_home_and_end(
    live_page: Page, showcase: Showcase
) -> None:
    tabs = live_page.locator('[data-tabs="tabs-default"] [role=tab]')
    tabs.first.focus()
    live_page.keyboard.press("ArrowRight")
    expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
    expect(live_page.locator("#tabs-default-timeline")).to_be_visible()
    expect(live_page.locator("#tabs-default-overview")).to_be_hidden()
    live_page.keyboard.press("End")
    expect(tabs.last).to_have_attribute("aria-selected", "true")
    live_page.keyboard.press("Home")
    expect(tabs.first).to_have_attribute("aria-selected", "true")
    _record(showcase.report, assertion="tabs: arrows, Home, End, panels follow")


def test_announcer_speaks_and_toast_waits_for_dismissal(
    live_page: Page, showcase: Showcase
) -> None:
    click_when_hittable(live_page.locator("[data-announce]"))
    expect(live_page.locator('[data-announcer="polite"]')).to_have_text(
        gettext("Reminder confirmed.")
    )
    toasts = live_page.locator("#behaviors [data-toast-region] .toast")
    expect(toasts).to_have_count(1)
    toasts.first.locator("[data-toast-dismiss]").click()
    expect(toasts).to_have_count(0)
    _record(showcase.report, assertion="announcer: polite text, dismissible toast")


def test_command_palette_opens_on_ctrl_k_and_closes_on_escape(
    live_page: Page, showcase: Showcase
) -> None:
    live_page.locator("#showcase-title").click()
    live_page.keyboard.press("Control+k")
    palette = live_page.locator("#live-palette")
    expect(palette).to_have_attribute("open", "")
    expect(live_page.locator("#live-palette-input")).to_be_focused()
    live_page.keyboard.type("agen")
    expect(
        live_page.locator("#live-palette-input-listbox [role=option]:visible")
    ).to_have_count(2)
    capture = _save(
        live_page, showcase.root / "behaviors" / "palette.png", full_page=False
    )
    live_page.keyboard.press("Escape")
    live_page.keyboard.press("Escape")
    expect(palette).not_to_have_attribute("open", "")
    _record(
        showcase.report,
        assertion="command palette: Ctrl+K, filter, Escape x2",
        capture=capture,
    )


def test_components_keep_their_native_baseline_without_javascript(
    showcase: Showcase,
) -> None:
    context = showcase.browser.new_context(
        viewport={"width": 1280, "height": 900}, java_script_enabled=False
    )

    def fulfil(route: Route) -> None:
        route.fulfill(
            status=OK_STATUS,
            content_type="text/html; charset=utf-8",
            body=showcase.html,
        )

    context.route(f"{showcase.base_url}{SHOWCASE_PATH}", fulfil)
    page = context.new_page()
    try:
        goto_settled(page, f"{showcase.base_url}{SHOWCASE_PATH}", wait_until="load")
        expect(page.locator("#live-drawer")).to_be_visible()
        expect(page.locator("[data-datetime-toggle]").first).to_be_hidden()
        expect(page.locator("#live-datetime-date")).to_be_editable()
        for key in ("overview", "timeline", "results", "documents"):
            expect(page.locator(f"#tabs-default-{key}")).to_be_visible()
        expect(page.locator("#resource_grid-default a").first).to_be_visible()
        capture = _save(
            page, showcase.root / "no-js" / "behaviors.png", full_page=False
        )
        _record(
            showcase.report,
            assertion="without JavaScript: drawer in flow, date text inputs, every tab"
            " panel and every grid slot link reachable",
            capture=capture,
        )
    finally:
        context.close()


def test_overflow_and_focus_checks_catch_clipped_labels_and_hidden_carets(
    showcase: Showcase,
) -> None:
    """The layout harness itself: its allowances must not hide real defects."""
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS["320"])
    try:
        tabs = page.locator('[data-primitive="tabs"][data-state="default"]')
        tabs.scroll_into_view_if_needed()
        # The tab list may scroll; that alone is not a defect.
        assert tabs.evaluate(OVERFLOW_JS, _flex_end_padding(page)) == []
        # A clipped label inside the scrolling list is.
        tabs.locator(".tab").first.evaluate(
            """(tab) => Object.assign(tab.style, {maxWidth: '24px', minWidth: '24px',
                 overflow: 'hidden', whiteSpace: 'nowrap'})"""
        )
        clipped = tabs.evaluate(OVERFLOW_JS, _flex_end_padding(page))
        assert any(entry.startswith("A.tab") for entry in clipped), clipped
        # Clipped text inside a table scroll region is caught as well.
        table = page.locator('[data-primitive="table"][data-state="default"]')
        table.locator("tbody th").first.evaluate(
            """(cell) => { const span = document.createElement('span');
                span.textContent = 'Nome longo que nao cabe';
                Object.assign(span.style, {display: 'block', width: '20px',
                  overflow: 'hidden', whiteSpace: 'nowrap'});
                cell.appendChild(span); }"""
        )
        assert any(
            entry.startswith("SPAN")
            for entry in table.evaluate(OVERFLOW_JS, _flex_end_padding(page))
        )

        # A textarea that is partly below the fold is not "within", wherever
        # its caret is: the whole focused box must be visible.
        page.set_viewport_size({"width": 320, "height": 640})
        probe = """([top, caretAtEnd]) => {
            const ta = document.createElement('textarea');
            ta.value = 'linha um\\nlinha dois\\nlinha tres';
            Object.assign(ta.style, {position: 'fixed', top: top + 'px', left: '8px',
              height: '100px', width: '200px', lineHeight: '24px', margin: '0'});
            document.body.appendChild(ta);
            ta.focus({preventScroll: true});
            const position = caretAtEnd ? ta.value.length : 0;
            ta.setSelectionRange(position, position);
            return ta.value.length;
        }"""
        for top, caret_at_end in ((600, True), (590, False)):
            page.evaluate(probe, [top, caret_at_end])
            partial_textarea = page.evaluate(FOCUS_JS)
            assert partial_textarea is not None
            assert partial_textarea["within"] is False, partial_textarea
            page.evaluate("document.activeElement.remove()")
        page.evaluate(probe, [100, True])
        visible_textarea = page.evaluate(FOCUS_JS)
        assert visible_textarea is not None
        assert visible_textarea["within"] is True, visible_textarea
        page.evaluate("document.activeElement.remove()")
        # Any other control must be fully inside the viewport.
        page.evaluate(
            """() => { const b = document.createElement('button');
                b.textContent = 'Sonda'; Object.assign(b.style, {position: 'fixed',
                top: '620px', left: '8px'}); document.body.appendChild(b);
                b.focus({preventScroll: true}); }"""
        )
        partial = page.evaluate(FOCUS_JS)
        assert partial is not None
        assert partial["within"] is False, partial
        _record(
            showcase.report,
            assertion="harness self-test: clipped tab and table labels are reported"
            " inside scroll regions; a partly off-screen textarea (caret at start"
            " or end) and a partly off-screen control fail 'within'",
        )
    finally:
        context.close()


def test_calendar_days_and_combobox_hold_at_320(showcase: Showcase) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS["320"])
    try:
        toggle = page.locator('[aria-controls="live-datetime-calendar"]')
        toggle.scroll_into_view_if_needed()
        toggle.click()
        calendar = page.locator("#live-datetime-calendar")
        expect(calendar).to_be_visible()
        days = calendar.locator(".datetime-day").evaluate_all(
            "(days) => days.map((d) => [d.getBoundingClientRect().width,"
            " d.getBoundingClientRect().height])"
        )
        assert len(days) >= 28
        assert min(width for width, _ in days) >= MIN_TARGET_PX - 0.5, days[:7]
        assert min(height for _, height in days) >= MIN_TARGET_PX - 0.5, days[:7]
        assert page.evaluate("document.scrollingElement.scrollWidth") <= 320
        calendar_capture = _save(
            page, showcase.root / "fixes-320" / "calendar-open.png", full_page=False
        )
        combo = page.locator("#live-combobox")
        combo.scroll_into_view_if_needed()
        combo.fill("ans")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        choice = page.locator('input[name="live-combobox_choice"]')
        expect(choice).to_have_value("p3")
        page.keyboard.press("Backspace")
        expect(choice).to_have_value("")
        combobox_capture = _save(
            page, showcase.root / "fixes-320" / "combobox-edited.png", full_page=False
        )
        confirmed = page.locator('[data-primitive="combobox"][data-state="success"]')
        confirmed.scroll_into_view_if_needed()
        confirmed.locator("[role=combobox]").fill("Ana")
        expect(confirmed.locator("[data-combobox-selection]")).to_be_hidden()
        confirmed_capture = _save(
            page,
            showcase.root / "fixes-320" / "combobox-confirmation-cleared.png",
            full_page=False,
        )
        _record(
            showcase.report,
            assertion="320px: every calendar day >= 44 x 44 without page overflow;"
            " editing the combobox clears the submitted choice and confirmation",
            smallest_day=[min(w for w, _ in days), min(h for _, h in days)],
            captures=[calendar_capture, combobox_capture, confirmed_capture],
        )
    finally:
        context.close()


def test_editor_shell_brings_a_focused_textarea_fully_into_view(
    showcase: Showcase,
) -> None:
    """Chromium only scrolls the caret line into view; the shell shows the box."""
    context, page = _open_showcase(showcase, VIEWPORTS["mobile-375"])
    try:
        textarea = page.locator("#editor-default-subjective")
        before = page.locator("#editor-default-title")
        # Park the textarea so only its first line is above the fold.
        page.evaluate(
            """() => {
                const ta = document.querySelector('#editor-default-subjective');
                const top = ta.getBoundingClientRect().top;
                window.scrollBy(0, top - innerHeight + 40);
            }"""
        )
        top = textarea.evaluate("(ta) => ta.getBoundingClientRect().top")
        assert top > page.evaluate("innerHeight") - 60
        before.evaluate("(heading) => heading.setAttribute('tabindex', '-1')")
        before.focus()
        page.keyboard.press("Tab")
        info = page.evaluate(FOCUS_JS)
        assert info is not None
        assert info["label"].startswith("#editor-default-subjective"), info
        assert info["within"] is True, info
        capture = _save(
            page,
            showcase.root / "fixes-375" / "editor-textarea-focus.png",
            full_page=False,
        )
        _record(
            showcase.report,
            assertion="editor shell: a keyboard-focused textarea is scrolled fully"
            " into view (box and ring), independent of the browser's caret scroll",
            capture=capture,
        )
    finally:
        context.close()


# --------------------------------------------------------------------------
# Page parts: spacing, page head, disclosures and notices
# --------------------------------------------------------------------------

MIN_GAP_PX = 8
# Every pair of visible buttons under one parent that is closer than this.
CLOSE_BUTTONS_JS = """(minimum) => {
  const buttons = Array.from(document.querySelectorAll('main button, main .button'))
    .filter((button) => button.checkVisibility({visibilityProperty: true}));
  const close = [];
  let checked = 0;
  for (const [index, button] of buttons.entries()) {
    const a = button.getBoundingClientRect();
    for (const other of buttons.slice(index + 1)) {
      if (other.parentElement !== button.parentElement) continue;
      const b = other.getBoundingClientRect();
      const beside = Math.max(b.left - a.right, a.left - b.right, 0);
      const below = Math.max(b.top - a.bottom, a.top - b.bottom, 0);
      const gap = Math.hypot(beside, below);
      checked += 1;
      if (gap < minimum - 0.5) {
        close.push([button.textContent.trim(), other.textContent.trim(), gap]);
      }
    }
  }
  return {checked, close};
}"""
# A form may keep its CSRF token between two controls, as the portal's home does.
HIDDEN_INPUT_BETWEEN_JS = """() => {
  const form = document.createElement('form');
  form.innerHTML = '<a class="button" href="#">Registro</a> '
    + '<input type="hidden"> <button type="submit">Sair</button>';
  document.querySelector('main').append(form);
}"""
# The parts of a page head, and the summary of its chip, from its top left corner.
HEAD_JS = """(head) => {
  const origin = head.getBoundingClientRect();
  const measure = (part) => {
    const box = part.getBoundingClientRect();
    return {name: part.classList[0] || part.localName,
      left: box.left - origin.left, right: box.right - origin.left,
      top: box.top - origin.top, bottom: box.bottom - origin.top};
  };
  return {width: origin.width, parts: Array.from(head.children, measure),
    summaries: Array.from(head.querySelectorAll('summary'), measure)};
}"""
NOTICE_JS = """(notice) => {
  const probe = document.createElement('div');
  probe.style.width = '65ch';
  notice.append(probe);
  const measure = probe.getBoundingClientRect().width;
  probe.remove();
  const style = getComputedStyle(notice);
  const walker = document.createTreeWalker(notice, NodeFilter.SHOW_TEXT);
  let text = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const range = document.createRange();
    range.selectNodeContents(node);
    text = Math.max(text, range.getBoundingClientRect().width);
  }
  return {width: notice.getBoundingClientRect().width, text, measure,
    room: notice.parentElement.getBoundingClientRect().width,
    padding: [style.paddingTop, style.paddingLeft]};
}"""


@pytest.mark.parametrize("viewport", ["1280", "320"])
def test_sibling_buttons_never_touch(viewport: str, showcase: Showcase) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS[viewport])
    try:
        page.evaluate(HIDDEN_INPUT_BETWEEN_JS)
        found = page.evaluate(CLOSE_BUTTONS_JS, MIN_GAP_PX)
        assert found["checked"] > 0
        assert found["close"] == []
        _record(
            showcase.report,
            assertion="no two sibling buttons are closer than 8px",
            viewport=viewport,
            pairs_checked=found["checked"],
        )
    finally:
        context.close()


def test_page_head_is_one_row_at_a_desk_and_wraps_on_a_phone(
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS["1280"])
    try:
        first = page.locator(".page-head > :first-child")
        assert first.count() == 4
        assert first.evaluate_all("(all) => all.every((e) => e.localName === 'h1')")
        head = page.locator('[data-page-head="complete"] .page-head')
        desk = head.evaluate(HEAD_JS)
        parts = desk["parts"]
        assert [part["name"] for part in parts] == [
            "h1",
            "page-head-context",
            "page-head-status",
            "page-head-tools",
        ]
        assert max(p["top"] for p in parts) < min(p["bottom"] for p in parts)
        for left, right in itertools.pairwise(parts):
            assert right["left"] - left["right"] >= 2 * MIN_GAP_PX - 0.5
        assert parts[-1]["right"] == pytest.approx(desk["width"], abs=1)

        page.set_viewport_size({"width": 320, "height": 640})
        for name in ("title", "complete", "chip", "long"):
            wrapped = page.locator(f'[data-page-head="{name}"] .page-head')
            phone = wrapped.evaluate(HEAD_JS)
            assert phone["parts"][0]["left"] == 0, name
            for part in phone["parts"]:
                assert part["right"] <= phone["width"] + 1, (name, part)
        # Tools that wrap start at the page's left edge, under the title.
        title, *_, tools = head.evaluate(HEAD_JS)["parts"]
        assert tools["left"] == title["left"]
        assert tools["top"] >= title["bottom"]
        _record(
            showcase.report,
            assertion="page head: title first, one row at 1280 with its tools at the"
            " end, wrapped inside its own width at 320",
            desk=desk,
        )
    finally:
        context.close()


@pytest.mark.parametrize("viewport", ["1280", "320"])
def test_a_chip_opens_in_place_in_the_page_head(
    viewport: str, showcase: Showcase
) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS[viewport])
    try:
        head = page.locator('[data-page-head="chip"] .page-head')
        summary = head.locator("summary")
        text = head.locator("details p")
        expect(text).to_be_hidden()
        closed = head.evaluate(HEAD_JS)
        summary.click()
        expect(text).to_be_visible()
        opened = head.evaluate(HEAD_JS)
        for before, after in zip(
            closed["parts"] + closed["summaries"],
            opened["parts"] + opened["summaries"],
            strict=True,
        ):
            if before["name"] != "chip-disclosure":
                assert after == pytest.approx(before, abs=0.5)
        assert page.evaluate("document.scrollingElement.scrollWidth <= innerWidth")
    finally:
        context.close()


@pytest.mark.parametrize("forced_colors", ["none", "active"])
def test_disclosures_open_by_keyboard_without_javascript(
    forced_colors: Literal["active", "none"], showcase: Showcase
) -> None:
    context = showcase.browser.new_context(
        viewport={"width": 375, "height": 812},
        forced_colors=forced_colors,
        java_script_enabled=False,
    )

    def fulfil(route: Route) -> None:
        route.fulfill(
            status=OK_STATUS,
            content_type="text/html; charset=utf-8",
            body=showcase.html,
        )

    context.route(f"{showcase.base_url}{SHOWCASE_PATH}", fulfil)
    page = context.new_page()
    try:
        goto_settled(page, f"{showcase.base_url}{SHOWCASE_PATH}", wait_until="load")
        for name in ("closed", "chip-closed"):
            part = page.locator(f'[data-disclosure="{name}"] details')
            summary = part.locator("summary")
            box = summary.bounding_box()
            assert box is not None
            assert min(box["width"], box["height"]) >= MIN_TARGET_PX, (name, box)
            # The chevron says open or closed, also when colors are forced.
            chevron = summary.locator(".icon")
            expect(part.locator("p")).to_be_hidden()
            expect(chevron).to_have_css("transform", "none")
            summary.focus()
            page.keyboard.press("Space")
            expect(part.locator("p")).to_be_visible()
            expect(chevron).not_to_have_css("transform", "none")
            page.keyboard.press("Space")
            expect(part.locator("p")).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize("viewport", ["1280", "320"])
def test_notices_fit_their_text_and_summaries_fit_their_form(
    viewport: str, showcase: Showcase
) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS[viewport])
    try:
        notices = page.locator("#status .feedback")
        rows = [notice.evaluate(NOTICE_JS) for notice in notices.all()]
        assert len(rows) >= len(STATES)
        for row in rows:
            assert row["padding"] == ["8px", "12px"], row
            # The text, its padding and its border; text that wraps fills the room.
            wanted = row["text"] + 26
            assert row["width"] <= min(row["room"], row["measure"]) + 1, row
            assert row["width"] <= wanted + 1 or row["width"] >= row["room"] - 1, row
        if viewport == "1280":
            assert min(row["width"] - row["room"] for row in rows) < -MIN_GAP_PX
        summary = page.locator("#stress-summary").bounding_box()
        field = page.locator("#stress-f1").bounding_box()
        assert summary is not None
        assert field is not None
        assert summary["x"] == pytest.approx(field["x"], abs=1)
        assert summary["width"] == pytest.approx(field["width"], abs=1)

        # The same summary beside its form, as on the duplicate review.
        form = page.locator('[data-stress="error-summary"] form')
        form.evaluate(
            """(form) => {
              const summary = form.firstElementChild;
              summary.dataset.focusError = '';
              form.before(summary);
            }"""
        )
        beside, room = (
            page.locator("#stress-summary").bounding_box(),
            form.bounding_box(),
        )
        assert beside is not None
        assert room is not None
        assert beside["width"] == pytest.approx(room["width"], abs=1)
    finally:
        context.close()


@pytest.mark.parametrize(("viewport", "top"), [("1280", "24px"), ("375", "16px")])
def test_a_page_beside_the_rail_starts_high(
    viewport: str, top: str, showcase: Showcase
) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS[viewport])
    try:
        page.evaluate("document.body.classList.add('has-rail')")
        expect(page.locator("main")).to_have_css("padding-top", top)
    finally:
        context.close()


def test_segmented_options_fill_their_track_inside_a_field(
    showcase: Showcase,
) -> None:
    context, page = _open_showcase(showcase, MATRIX_VIEWPORTS["375"])
    try:
        group = page.locator('[data-primitive="segmented"][data-state="default"]')
        # The preferences page puts the group in a field, whose labels are blocks.
        group.locator(".segmented").evaluate("(group) => group.classList.add('field')")
        boxes = group.locator(".segmented-option").evaluate_all(
            """(options) => options.map((option) => {
              const track = option.parentElement;
              const box = option.getBoundingClientRect();
              const text = option.querySelector('span').getBoundingClientRect();
              return {height: box.height, off: (text.top + text.bottom) / 2
                - (box.top + box.bottom) / 2, margin: getComputedStyle(option).margin,
                rows: new Set(Array.from(track.children, (one) => one.offsetTop)).size,
                spare: track.clientHeight - box.height};
            })"""
        )
        assert boxes
        for box in boxes:
            assert box["height"] >= MIN_TARGET_PX, box
            assert abs(box["off"]) <= 1, box
            assert box["margin"] == "0px", box
            assert box["rows"] > 1 or box["spare"] <= 4, box
    finally:
        context.close()


# --------------------------------------------------------------------------
# Visit scale and tables
# --------------------------------------------------------------------------

VISIT_STATES_JS = """(states) => states.map((state) => {
  const box = state.getBoundingClientRect();
  const glyph = state.querySelector('svg');
  const style = getComputedStyle(state);
  return {status: state.dataset.visitState, word: state.innerText.trim(),
    ink: style.color, stroke: getComputedStyle(glyph).stroke,
    glyph: glyph.getBoundingClientRect().width, height: box.height,
    line: parseFloat(style.lineHeight),
    struck: style.textDecorationLine.includes('line-through')};
})"""
# WebKit answers the forced-colors query without forcing any color.
FORCES_COLORS_JS = """() => {
  const probe = document.body.appendChild(document.createElement('i'));
  probe.style.color = 'rgb(1, 2, 3)';
  const forced = getComputedStyle(probe).color !== 'rgb(1, 2, 3)';
  probe.remove();
  return forced;
}"""
# The boxes of a record's texts and of its action, from the table's top left.
RECORD_JS = """(row) => {
  const origin = row.closest('table').getBoundingClientRect();
  const place = (box) => ({left: box.left - origin.left, top: box.top - origin.top,
    right: origin.right - box.right, bottom: box.bottom - origin.top});
  const text = (cell) => {
    const range = document.createRange();
    range.selectNodeContents(cell);
    return place(range.getBoundingClientRect());
  };
  const action = row.querySelector('.button');
  return {row: place(row.getBoundingClientRect()),
    texts: Array.from(row.cells).slice(0, -1).map(text),
    action: action && place(action.getBoundingClientRect())};
}"""
# Where the first words of each part of a row stand, from the top of the row.
BASELINES_JS = """(row) => {
  const parts = row.querySelectorAll('th, .badge, .num, .button');
  return Array.from(parts, (part) => {
    const words = document.createTreeWalker(part, NodeFilter.SHOW_TEXT);
    while (words.nextNode() && !words.currentNode.data.trim());
    const text = words.currentNode;
    const line = document.createElement('span');
    const mark = document.createElement('span');
    mark.style.display = 'inline-block';
    text.before(line);
    line.append(text, mark);
    const baseline = mark.getBoundingClientRect().bottom;
    line.replaceWith(text);
    return baseline - row.getBoundingClientRect().top;
  });
}"""


def _middle(box: dict[str, float]) -> float:
    return (box["top"] + box["bottom"]) / 2


TABLE_ROLES = {
    "table": "table",
    "thead": "rowgroup",
    "tbody": "rowgroup",
    "tr": "row",
    "thead th": "columnheader",
    "tbody th": "rowheader",
    "td": "cell",
}


@pytest.mark.parametrize("mode", ["light", "dark", "forced"])
def test_every_visit_state_reads_without_its_color(
    mode: str, showcase: Showcase
) -> None:
    forced = mode == "forced"
    context, page = _open_showcase(
        showcase,
        MATRIX_VIEWPORTS["1280"],
        forced_colors="active" if forced else None,
        preferences=("light" if forced else mode, "comfortable"),
    )
    try:
        scale = page.locator("[data-visit-scale]")
        states = scale.locator("[data-visit-state]").evaluate_all(VISIT_STATES_JS)
        # Each of the nine stored statuses, and a scheduled visit that is late.
        assert len(states) == len({state["status"] for state in states}) + 1 == 10
        assert len({state["word"] for state in states}) == len(states)
        for state in states:
            # The word is the whole text of its cell, so it is heard once.
            cell = scale.get_by_role("cell", name=state["word"], exact=True)
            expect(cell).to_have_count(1)
            assert state["stroke"] == state["ink"], state
            assert state["glyph"] == 16, state
            assert state["height"] < 2 * state["line"], state
            assert state["struck"] is (state["status"] == "cancelled"), state
        if page.evaluate(FORCES_COLORS_JS):
            assert forced
            # One ink for every state: word and glyph carry all of it.
            assert len({state["ink"] for state in states}) == 1
        else:
            rows = scale.evaluate(CONTRAST_JS)
            assert rows
            assert [row for row in rows if row["ratio"] < MIN_CONTRAST] == []
        capture = showcase.root / "visit-scale" / f"{mode}.png"
        capture.parent.mkdir(mode=0o700, exist_ok=True)
        capture.write_bytes(scale.screenshot())
        capture.chmod(0o600)
        _record(
            showcase.report,
            assertion="ten visit states: a word and a glyph each, in every color mode",
            mode=mode,
            capture=str(capture),
            states=states,
        )
    finally:
        context.close()


@pytest.mark.parametrize(("density", "height"), [("comfortable", 56), ("compact", 52)])
def test_a_table_row_with_a_button_keeps_its_height(
    density: str, height: int, showcase: Showcase
) -> None:
    context, page = _open_showcase(
        showcase, MATRIX_VIEWPORTS["1280"], preferences=("light", density)
    )
    try:
        table = page.locator('[data-table="records"] .table')
        rows = [row.evaluate(RECORD_JS) for row in table.locator("tbody tr").all()]
        measured = [
            row["row"]["bottom"] - row["row"]["top"] for row in rows if row["action"]
        ]
        assert measured == [pytest.approx(height, abs=0.25)] * 2
        # Name, state, amount and action stand on one line.
        lines = table.locator("tbody tr").first.evaluate(BASELINES_JS)
        assert len(lines) == 4
        assert lines == [pytest.approx(lines[0], abs=0.25)] * 4
        # Amounts end on one line, under the end of their heading.
        heading = table.locator("thead .num").evaluate(
            """(cell) => {
              const range = document.createRange();
              range.selectNodeContents(cell);
              return cell.closest('table').getBoundingClientRect().right
                - range.getBoundingClientRect().right;
            }"""
        )
        for row in rows:
            assert row["texts"][-1]["right"] == pytest.approx(heading, abs=1), row
        expect(table.locator("thead .num")).to_have_css("font-size", "13px")
        expect(table.locator("tbody .num").first).to_have_css(
            "font-variant-numeric", "tabular-nums"
        )
        # No stripes, and a hidden caption leaves no gap above the headings.
        stripes = table.locator("tbody tr").evaluate_all(
            "(rows) => rows.map((row) => getComputedStyle(row).backgroundColor)"
        )
        assert len(set(stripes)) == 1
        assert table.evaluate(
            "(t) => t.tHead.getBoundingClientRect().top - t.getBoundingClientRect().top"
        ) == pytest.approx(0, abs=1)
    finally:
        context.close()


@pytest.mark.parametrize("density", ["comfortable", "compact"])
@pytest.mark.parametrize("width", [390, 320])
def test_an_ordinary_record_is_two_lines_on_a_phone(
    width: int, density: str, showcase: Showcase
) -> None:
    context, page = _open_showcase(
        showcase, (width, 844), preferences=("light", density)
    )
    try:
        specimen = page.locator('[data-table="records"]')
        rows = specimen.locator("tbody tr")
        records = [row.evaluate(RECORD_JS) for row in rows.all()]
        assert [bool(record["action"]) for record in records] == [True, True, False]
        for record in records:
            name, *facts = record["texts"]
            assert all(fact["top"] >= name["bottom"] - 1 for fact in facts), record
            # Amounts end where the actions do, at the end of the table.
            assert facts[-1]["right"] == pytest.approx(0, abs=1), record
        # A name, a state, a date and an amount, with a long and a short action.
        for record in records[:2]:
            (name, *facts), action = record["texts"], record["action"]
            assert name["bottom"] - name["top"] < 30, record
            middles = [_middle(fact) for fact in facts]
            assert middles == [pytest.approx(middles[0], abs=2)] * 3, record
            assert action["right"] == pytest.approx(0, abs=1), record
            assert action["bottom"] - action["top"] == pytest.approx(44, abs=0.5)
            assert _middle(action) == pytest.approx(_middle(name), abs=2), record
            assert action["bottom"] <= min(fact["top"] for fact in facts) + 1, record
        # A longer name wraps; no text is cut, covered or off the page.
        assert specimen.evaluate(TEXT_OVERLAP_JS) == []
        cut = "(parts) => parts.filter((p) => p.scrollWidth > p.clientWidth).length"
        assert rows.locator("th, td, .button").evaluate_all(cut) == 0
        region = specimen.locator(".table-scroll")
        assert region.evaluate("(r) => r.scrollWidth <= r.clientWidth")
        # An element that changes display can lose its role: the markup names them.
        for selector, role in TABLE_ROLES.items():
            found = specimen.locator(selector)
            assert found.count() > 0, selector
            for element in found.all():
                expect(element).to_have_attribute("role", role)
    finally:
        context.close()


# --------------------------------------------------------------------------
# The budget and reflow helpers themselves: each page below breaks one rule
# --------------------------------------------------------------------------

STATIC_HTML = """<!doctype html><html lang="pt-BR"><head><style>
  body, p { margin: 0 }
  .visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden }
  %s</style></head><body>%s</body></html>"""
WORK = "<p data-work-start>Consulta das 09:00</p>"
UNSEEN = "1280x900: expected one visible [data-work-start], found 0 of 1 in the page: "


@pytest.fixture
def static_page(showcase: Showcase) -> Iterator[Page]:
    """Yield an empty page whose viewport is none of the checked ones."""
    context = showcase.browser.new_context(viewport={"width": 1000, "height": 700})
    yield context.new_page()
    context.close()


@pytest.mark.parametrize(
    ("style", "body", "reason"),
    [
        pytest.param(
            "",
            "<p>Nada marcado</p>",
            "1280x900: expected one visible [data-work-start], found 0 of 0",
            id="no-marker",
        ),
        pytest.param(
            "",
            WORK * 2,
            "1280x900: expected one visible [data-work-start], found 2 of 2 in the"
            " page: p at 0px, p at ",
            id="two-markers",
        ),
        pytest.param(
            "p { display: none }",
            WORK,
            "1280x900: expected one visible [data-work-start], found 0 of 1",
            id="hidden-marker",
        ),
        pytest.param(
            "",
            f"<details><summary>Mais</summary>{WORK}</details>",
            "1280x900: expected one visible [data-work-start], found 0 of 1",
            id="marker-in-a-closed-disclosure",
        ),
        pytest.param(
            "",
            '<p class="visually-hidden" data-work-start>Consulta das 09:00</p>',
            "1280x900: expected one visible [data-work-start], found 0 of 1",
            id="marker-of-one-pixel",
        ),
        pytest.param(
            "div { height: 0; overflow: hidden }",
            f"<div>{WORK}</div>",
            UNSEEN + "p is cut off",
            id="marker-in-a-box-without-height",
        ),
        pytest.param(
            "div { height: 6px; overflow: clip }",
            f"<div>{WORK}</div>",
            UNSEEN + "p is cut off",
            id="marker-cut-to-a-sliver",
        ),
        pytest.param(
            "p { position: absolute; left: -9999px }",
            WORK,
            UNSEEN + "p is cut off",
            id="marker-beside-the-page",
        ),
        pytest.param(
            "div { opacity: 0 }",
            f"<div>{WORK}</div>",
            UNSEEN + "p is hidden",
            id="transparent-marker",
        ),
        pytest.param(
            "p { content-visibility: hidden; height: 40px }",
            WORK,
            UNSEEN + "p is hidden",
            id="marker-that-skips-its-content",
        ),
        pytest.param(
            "p { clip-path: inset(50%) }",
            WORK,
            UNSEEN + "p is not drawn",
            id="marker-clipped-to-nothing",
        ),
        pytest.param(
            "header { position: fixed; width: 100%; height: 56px; background: navy }",
            f"<header>Menu</header>{WORK}",
            UNSEEN + "p is behind header",
            id="marker-behind-a-top-bar",
        ),
        pytest.param(
            "nav { position: fixed; width: 200px; height: 100%; background: navy }",
            f"<nav>Menu</nav>{WORK}",
            UNSEEN + "p is behind nav",
            id="marker-behind-a-side-bar",
        ),
        pytest.param(
            "section { height: 80px } p { opacity: 0 }",
            "<section data-work-start><p>Carregando</p></section>",
            UNSEEN + "section is empty",
            id="marker-without-visible-content",
        ),
        pytest.param(
            "body { padding-top: 600px }",
            WORK,
            "1280x900: the work starts 600px down, over the budget of 320px (p)",
            id="too-low",
        ),
        pytest.param(
            "@media (max-width: 375px) { body { padding-top: 600px } }",
            WORK,
            "375x812: the work starts 600px down, over the budget of 320px (p)",
            id="too-low-on-a-phone",
        ),
    ],
)
def test_work_start_check_names_what_is_wrong(
    style: str, body: str, reason: str, static_page: Page
) -> None:
    static_page.set_content(STATIC_HTML % (style, body))
    with pytest.raises(AssertionError, match=re.escape(reason)):
        assert_work_starts(static_page)


@pytest.mark.parametrize(
    ("style", "body"),
    [
        pytest.param(
            "div { height: 200px; overflow: auto } i { display: block; height: 900px }",
            f"<div>{WORK}<i></i></div>",
            id="in-a-region-that-scrolls",
        ),
        pytest.param("p { opacity: 0.6 }", WORK, id="faded"),
        pytest.param("p { pointer-events: none }", WORK, id="not-clickable"),
        pytest.param(
            "div { position: fixed; inset: 0 }",
            f"{WORK}<div></div>",
            id="under-a-clear-layer",
        ),
        pytest.param(
            "div { position: fixed; inset: 0; background: navy; opacity: 0 }",
            f"{WORK}<div></div>",
            id="under-an-invisible-layer",
        ),
        pytest.param(
            """div { position: relative; width: 300px } input { width: 100% }
            button { position: absolute; inset: 0 0 0 auto }""",
            "<div><input data-work-start><button>Limpar</button></div>",
            id="field-with-a-button-at-its-end",
        ),
        pytest.param(
            "p { width: 14ch }",
            "<p>Agora: <span data-work-start>Ana Beatriz às 09:00</span></p>",
            id="text-that-starts-mid-line",
        ),
        pytest.param(
            "p { width: 90px; padding: 14px; border-radius: 40px }", WORK, id="pill"
        ),
    ],
)
def test_work_start_check_accepts_what_people_can_see(
    style: str, body: str, static_page: Page
) -> None:
    static_page.set_content(STATIC_HTML % (style, body))
    assert_work_starts(static_page)


@pytest.mark.parametrize("width", [320, 375, 768, 1024, 1280])
def test_reflow_check_finds_a_sideways_scroll_at_each_width(
    width: int, static_page: Page
) -> None:
    style = f"@media (width: {width}px) {{ main {{ width: {width + 40}px }} }}"
    static_page.set_content(STATIC_HTML % (style, "<main>Agenda</main>"))
    reason = (
        rf"^{width}x\d+: the page scrolls sideways, {width + 40}px of content in"
        rf" {width}px; main reaches furthest"
    )
    with pytest.raises(AssertionError, match=reason):
        assert_reflows(static_page)


def test_reflow_check_finds_a_sideways_scroll_only_zoom_shows(
    static_page: Page,
) -> None:
    style = "@media (width: 1280px) { main { width: 700px } }"
    static_page.set_content(STATIC_HTML % (style, "<main>Agenda</main>"))
    with pytest.raises(
        AssertionError, match=r"^1280x900 at 200% zoom: the page scrolls sideways"
    ):
        assert_reflows(static_page)


@pytest.mark.parametrize("wrap", ["anywhere", "normal"])
@pytest.mark.parametrize("tag", ["label", "legend"])
def test_reflow_check_finds_a_label_narrower_than_its_longest_word(
    tag: str, wrap: str, static_page: Page
) -> None:
    # Whether the word breaks inside itself or sticks out of its box.
    style = f"{tag} {{ display: block; width: 60px; overflow-wrap: {wrap} }}"
    label = f"<{tag}>Identificador do paciente</{tag}>"
    body = f"<fieldset>{label}</fieldset>"
    static_page.set_content(STATIC_HTML % (style, body))
    reason = (
        r"^320x640: a label is narrower than its longest word:"
        r" 'Identificador do paciente' has 6\dpx and needs \d+px$"
    )
    with pytest.raises(AssertionError, match=reason):
        assert_reflows(static_page)


@pytest.mark.parametrize(
    ("style", "label"),
    [
        pytest.param("", "Identif<b>icador</b>", id="word-with-markup"),
        pytest.param("", "Sala&nbsp;de&nbsp;espera", id="no-break-spaces"),
        pytest.param("label { white-space: nowrap }", "Sala de espera", id="no-wrap"),
        pytest.param(
            "i { display: inline-block; width: 24px }",
            "<i></i>Convênios",
            id="word-beside-a-glyph",
        ),
    ],
)
def test_reflow_check_measures_all_that_cannot_break(
    style: str, label: str, static_page: Page
) -> None:
    style = f"label {{ display: block; width: %s; font: 16px monospace }} {style}"
    body = f"<label>{label}</label>"
    static_page.set_content(STATIC_HTML % (style % "75px", body))
    needs = r" has 75px and needs (7[7-9]|[89]\d|1\d\d)px$"
    with pytest.raises(AssertionError, match=needs):
        assert_reflows(static_page)
    static_page.set_content(STATIC_HTML % (style % "min-content", body))
    assert_reflows(static_page)


@pytest.mark.parametrize("overflow", ["hidden", "clip"])
@pytest.mark.parametrize("box", ["main", "section"])
def test_reflow_check_finds_content_the_page_cuts_off(
    box: str, overflow: str, static_page: Page
) -> None:
    # Hiding what is too wide stops the scroll, not the problem.
    style = f"{box} {{ overflow-x: {overflow} }} div {{ width: 1400px }}"
    body = "<main><section><div>Agenda</div></section></main>"
    static_page.set_content(STATIC_HTML % (style, body))
    reason = rf"^320x640: {box} hides content, 1400px wide in 320px$"
    with pytest.raises(AssertionError, match=reason):
        assert_reflows(static_page)


@pytest.mark.parametrize(
    ("check", "style"),
    [
        pytest.param(assert_work_starts, "main { padding-top: 600px }", id="work"),
        pytest.param(assert_reflows, "main { width: 1400px }", id="reflow"),
    ],
)
def test_first_viewport_checks_restore_the_page_after_a_failure(
    check: Callable[[Page], None], style: str, static_page: Page
) -> None:
    style += " body { height: 3000px }"
    static_page.set_content(STATIC_HTML % (style, f"<main>{WORK}</main>"))
    view = "[document.documentElement.style.zoom, scrollY, innerWidth, innerHeight]"
    static_page.evaluate("document.documentElement.style.zoom = '1.25'")
    static_page.evaluate("scrollTo(0, 400)")
    before = static_page.evaluate(view)
    assert before[0] == "1.25"
    assert before[1] > 0
    with pytest.raises(AssertionError):
        check(static_page)
    assert static_page.evaluate(view) == before


def test_first_viewport_checks_accept_a_sound_page_and_restore_it(
    static_page: Page,
) -> None:
    style = """main { padding-top: 320px }
      .fit { display: block; width: min-content }
      .region { overflow-x: auto } .region div { width: 2000px }
      .end { overflow: hidden; white-space: nowrap; text-overflow: ellipsis }"""
    # Starts exactly at the budget; one marker shows. The label is as wide as
    # its longest piece, and the only wide thing scrolls in its own region.
    body = f"""<main>{WORK}<p data-work-start hidden>Fila vazia</p>
      <label class="fit">Pré-consulta/retorno<b class="visually-hidden">Observação</b>
      </label><label hidden>Oculto</label>
      <details><summary>Mais</summary><label>Observações</label></details>
      <p class="end">Consulta de retorno com exames e orientações por escrito</p>
      <input value="Consulta de retorno com exames" size="4">
      <div class="region"><div>08:00 a 18:00</div></div></main>"""
    static_page.set_content(STATIC_HTML % (style, body))

    assert_work_starts(static_page)
    assert_reflows(static_page)

    assert static_page.viewport_size == {"width": 1000, "height": 700}
    assert static_page.evaluate("document.documentElement.style.zoom") == ""
