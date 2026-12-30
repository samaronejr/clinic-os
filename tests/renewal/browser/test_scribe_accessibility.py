"""Keyboard capture and physical-window-equivalent 200%/400% reflow evidence."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import pytest
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser._first_viewport import assert_seen
from renewal.browser._navigation import goto_settled
from renewal.browser._page_wait import evaluate_js
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    full_page_screenshot,
    grant_capture_audio,
    new_context,
)
from renewal.browser.test_scribe_capture import (
    capture_page,
    consent_to_capture,
    fake_microphone,
    open_capture,
    save_manual_note,
    supported,
)
from renewal.browser.test_workspace_navigation import (
    DRAWN_FOCUS_JS,
    ENLARGE_JS,
    MIN_TARGET_PX,
    VIEWS,
    assert_who_and_allergy_together,
    open_hardest_patient,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from playwright.sync_api import Page

__all__ = ("capture_page",)


# In a lower window the bottom bar ends the page while a capture is open.
BAR_STAYS_FROM_PX = 640
# A key press of no length is over before a frame comes, and Firefox scrolls after it.
# One such press in four ended well by chance, so one alone proves nothing.
SHORT_TABS = 4
# The sentence that names each state comes first in its notice.
NOTICES = {
    "recording": (
        "[data-capture-indicator]",
        "Audio capture is active. Open recording controls.",
    ),
    "paused": (
        ".scribe-persistent--paused",
        "Recording paused. Resume explicitly when you are ready.",
    ),
}
# What the capture script paints for a state, for an engine without the encoder.
PAINT_STATE_JS = """(phase) => {
  const panel = document.querySelector('[data-scribe-capture]');
  panel.dataset.phase = phase;
  panel.querySelector('[data-capture-indicator]').hidden = phase !== 'recording';
  document.body.toggleAttribute('data-scribe-live', phase === 'recording');
}"""
# What stands at the foot of a phone while it records, read without changing the page.
FOOT_JS = """() => {
  const box = (selector) => {
    const {left, top, right, bottom, width, height} =
      document.querySelector(selector).getBoundingClientRect();
    return {left, top, right, bottom, width, height};
  };
  return {indicator: box('[data-capture-indicator]'), bar: box('.nav-list'),
    menu: box('#nav-more'), end: box('.site-footer a'), height: innerHeight};
}"""


def _assert_recording_stays_in_view(page: Page) -> None:
    """Nothing covers the indicator: not the bar, not "Mais", at the page's end too.

    It covers neither the patient and the allergy nor the note field that Tab reaches.
    """
    indicator = page.locator("[data-capture-indicator]")
    page.evaluate("() => scrollTo(0, 0)")
    assert_seen(page.locator(".patient-banner-name, .patient-banner .badge"))
    assert_seen(indicator)
    foot = page.evaluate(FOOT_JS)
    if foot["height"] >= BAR_STAYS_FROM_PX:
        assert foot["bar"]["bottom"] == foot["height"], foot
        assert foot["indicator"]["bottom"] < foot["bar"]["top"], foot
    more, menu = page.locator(".nav-more-button"), page.locator("#nav-more")
    more.scroll_into_view_if_needed()
    assert_seen(page.locator(".nav-list > li > :is(a, button)"))
    assert_seen(indicator)
    more.click()
    expect(menu).to_be_visible()
    assert_seen(menu.locator(".nav-link").first)
    assert_seen(indicator)
    foot = page.evaluate(FOOT_JS)
    assert foot["menu"]["top"] >= 0, foot
    assert foot["menu"]["bottom"] <= foot["indicator"]["top"], foot
    more.click()
    expect(menu).to_be_hidden()
    page.locator(".site-footer a").focus()
    foot = page.evaluate(FOOT_JS)
    assert foot["end"]["bottom"] <= foot["indicator"]["top"], foot
    for _ in range(SHORT_TABS):
        page.locator("#id_objective").focus()
        page.keyboard.press("Tab")
        expect(page.locator("#id_assessment")).to_be_focused()
        field, foot = evaluate_js(page, DRAWN_FOCUS_JS), page.evaluate(FOOT_JS)
        assert field["top"] >= 0, field
        assert field["bottom"] <= foot["indicator"]["top"], (field, foot)


def _assert_state_seen(page: Page, state: str) -> None:
    """The mark and the words that name the state show, with a way to the controls."""
    selector, message = NOTICES[state]
    words = gettext(message).partition(". ")[0] + "."
    way = page.locator(f"{selector} a")
    assert_seen(way, only=words)
    assert_seen(page.locator(f"{selector} .scribe-mark"))
    target = way.bounding_box()
    assert target is not None
    assert min(target["width"], target["height"]) >= MIN_TARGET_PX, target


def _state_check(page: Page, state: str) -> Callable[[], None]:
    """Look for this state at every step of a scroll."""

    def look() -> None:
        _assert_state_seen(page, state)

    return look


@pytest.mark.parametrize("social", [False, True], ids=["one-name", "social-name"])
def test_allergy_name_and_recording_state_are_always_seen_together(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    social: bool,
) -> None:
    """While it records and while it is paused, at every size of window and text."""
    page, base = capture_page, renewal_base_url
    fake_microphone(page)
    there, visit = open_hardest_patient(
        page,
        base,
        availability_staff,
        "2036-05-07" if social else "2036-05-06",
        social=social,
    )
    consent_to_capture(there, visit)
    goto_settled(page, f"{base}/ehr/clinics/{there['clinic_a']}/encounter/")
    panel = page.locator("[data-scribe-capture]")
    native = supported(page)
    for state, action in (("recording", "start"), ("paused", "pause")):
        page.set_viewport_size({"width": 390, "height": 844})
        evaluate_js(page, ENLARGE_JS, {})
        if native:
            page.locator(f'[data-capture-action="{action}"]').click()
        else:
            page.evaluate(PAINT_STATE_JS, state)
        expect(panel).to_have_attribute("data-phase", state)
        for view, (size, style) in VIEWS.items():
            page.set_viewport_size(size)
            evaluate_js(page, ENLARGE_JS, style)
            assert_who_and_allergy_together(page, also=_state_check(page, state))
            page.screenshot(
                path=str(renewal_artifact_root / f"three-{social}-{state}-{view}.png")
            )
            # The state also shows at the end of the page, above it the bottom bar.
            evaluate_js(page, "() => scrollTo(0, 1e6)")
            _assert_state_seen(page, state)
            assert_seen(page.locator(".nav-list a").first)
    if native:
        page.locator('[data-capture-action="stop"]').click()
        expect(panel).to_have_attribute("data-phase", "done")
        expect(page.locator(".scribe-persistent--paused")).to_be_hidden()


def _activate_with_keyboard(
    page: Page, selector: str, *, backward: bool = False
) -> int:
    """Traverse actual Tab stops in either direction, never script focus."""
    target = page.locator(selector)
    expect(target).to_be_visible()
    expect(target).to_be_enabled()
    assert target.evaluate("el => el.tagName === 'BUTTON'")
    tabs = 0
    for _ in range(120):
        if target.evaluate("el => el === document.activeElement"):
            break
        if backward:
            page.keyboard.press("Shift+Tab")
        else:
            page.keyboard.press("Tab")
        tabs += 1
    expect(target).to_be_focused()
    assert target.evaluate("""el => {
      const style = getComputedStyle(el);
      return style.outlineStyle !== 'none' || style.boxShadow !== 'none';
    }""")
    page.keyboard.press("Space")
    return tabs


@pytest.mark.parametrize("zoom", [2, 4])
def test_keyboard_capture_reflows_at_zoom_with_reduced_motion(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    zoom: int,
) -> None:
    # Given: a 1280x1000 physical window represented at 200% or 400% zoom.
    original = capture_page
    open_capture(
        original,
        renewal_base_url,
        availability_staff,
        "2036-05-02" if zoom == 2 else "2036-05-03",
    )
    browser = original.context.browser
    assert browser is not None
    context = new_context(
        browser,
        media=True,
        viewport={"width": 1280 // zoom, "height": 1000 // zoom},
        device_scale_factor=zoom,
        reduced_motion="reduce",
        locale="pt-BR",
        storage_state=original.context.storage_state(),
    )
    grant_capture_audio(context, renewal_base_url)
    scene = context.new_page()
    scene.set_default_timeout(20_000)
    fake_microphone(scene)
    actions: dict[str, int] = {}
    try:
        goto_settled(scene, original.url)
        scene.evaluate(
            "theme => { document.documentElement.dataset.theme = theme; }",
            "light" if zoom == 2 else "dark",
        )
        panel = scene.locator("[data-scribe-capture]")
        native = supported(scene)

        # When: only Tab, Shift+Tab and Space activate the native controls.
        actions["start"] = _activate_with_keyboard(
            scene, '[data-capture-action="start"]'
        )
        if native:
            expect(panel).to_have_attribute("data-phase", "recording")
            expect(panel).to_have_attribute(
                "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
            )
            _assert_recording_stays_in_view(scene)
        else:
            expect(panel).to_have_attribute("data-state", "disabled")
        metrics = scene.evaluate("""() => ({
          css_width: innerWidth, document_width: document.documentElement.scrollWidth,
          device_ratio: devicePixelRatio,
          reduced_motion: matchMedia('(prefers-reduced-motion: reduce)').matches,
          buttons: [...document.querySelectorAll('[data-capture-action]')]
            .filter(el => el.getClientRects().length)
            .map(el => ({height: el.getBoundingClientRect().height,
              width: el.getBoundingClientRect().width,
              transition: getComputedStyle(el).transitionDuration}))
        })""")
        full_page_screenshot(
            scene, renewal_artifact_root / f"scribe-zoom-{zoom * 100}.png"
        )
        check_page(
            scene,
            base_url=renewal_base_url,
            artifact_root=renewal_artifact_root,
            state=f"scribe-zoom-{zoom * 100}",
        )
        if native:
            actions["patient_dialog"] = _activate_with_keyboard(
                scene, ".patient-banner-close", backward=True
            )
            expect(scene.locator("[data-capture-dialog]")).to_be_visible()
            scene.screenshot(
                path=str(renewal_artifact_root / f"scribe-dialog-{zoom * 100}.png")
            )
            actions["keep"] = _activate_with_keyboard(
                scene, '[data-capture-choice="keep"]'
            )
            expect(scene.locator("[data-capture-dialog]")).not_to_be_visible()
            expect(panel).to_have_attribute("data-phase", "recording")
            for action, phase in (
                ("pause", "paused"),
                ("resume", "recording"),
                ("stop", "done"),
            ):
                actions[action] = _activate_with_keyboard(
                    scene, f'[data-capture-action="{action}"]'
                )
                expect(panel).to_have_attribute("data-phase", phase)
        else:
            save_manual_note(scene)

        # Then: controls remain operable, visible, bounded, and motion-reduced.
        assert metrics["device_ratio"] == zoom
        assert metrics["css_width"] == 1280 // zoom
        assert metrics["document_width"] <= metrics["css_width"]
        assert metrics["reduced_motion"] is True
        assert metrics["buttons"]
        assert all(
            button["height"] >= 44
            and button["width"] >= 44
            and button["transition"] == "0s"
            for button in metrics["buttons"]
        )
        (renewal_artifact_root / f"accessibility-{zoom * 100}.json").write_text(
            json.dumps(
                {
                    "level": "L1",
                    "zoom_percent": zoom * 100,
                    "method": "device-scale factor and halved/quartered viewport",
                    "native_capture": native,
                    "metrics": metrics,
                    "keyboard_tab_counts": actions,
                    "physical_assistive_technology": "BLOCKED-ON-EG",
                },
                sort_keys=True,
            )
            + "\n"
        )
    finally:
        context.close()
