"""Exact request and HTMX-settle subscriptions shared by patient-record journeys."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from playwright.sync_api import expect

from renewal.browser._navigation import expect_document

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page


def submit(
    page: Page, button: Locator, *, status: int = 200, keyboard: bool = False
) -> None:
    """Subscribe before the native command and await its actual rendered response."""
    before = page.locator("#patient-workspace").get_attribute("data-workspace-render")
    token = uuid4().hex
    enhanced = page.evaluate("() => Boolean(window.htmx)")
    if enhanced:
        page.evaluate(
            """token => {
              const settled = event => {
                if (event.detail.target?.id !== "patient-workspace") return;
                document.documentElement.dataset.workspaceSettled = token;
                document.removeEventListener("htmx:afterSettle", settled);
              };
              document.addEventListener("htmx:afterSettle", settled);
            }""",
            token,
        )
    # A followed link stays in the address, and no request carries it.
    url = page.url.partition("#")[0]
    with page.expect_response(
        lambda response: response.url == url and response.request.method == "POST"
    ) as pending:
        if keyboard:
            with expect_document(
                page, wait_until="boosted_post" if enhanced else "load"
            ):
                expect(button).to_be_focused()
                page.keyboard.press("Enter")
        else:
            button.click()
    assert pending.value.status == status
    expect(page.locator("#patient-workspace")).not_to_have_attribute(
        "data-workspace-render", before or ""
    )
    if enhanced:
        expect(page.locator("html")).to_have_attribute("data-workspace-settled", token)
    expect(button).to_be_enabled()
    expect(page.locator("#patient-workspace.htmx-settling")).to_have_count(0)


def reveal(page: Page, key: str) -> Locator:
    """The button of a section, which may stand behind a closed "Mais"."""
    button = page.locator(f'button[name="tab"][value="{key}"]')
    more = page.locator(".patient-workspace-more", has=button)
    if more.count() and more.get_attribute("open") is None:
        more.locator("summary").click()
    return button


def tab(page: Page, key: str) -> None:
    """Navigate through the same native form command as a clinician."""
    submit(page, reveal(page, key))


def keyboard_section(page: Page, key: str, width: int) -> None:
    """Reach and activate a section with the visible navigation control."""
    tabs = page.locator('#patient-workspace button[name="tab"]')
    target = page.locator(f'#patient-workspace button[name="tab"][value="{key}"]')
    picker = page.locator("#patient-workspace-section")
    if width < 768:
        expect(target).to_be_hidden()
        expect(picker).to_be_visible()
        index = picker.evaluate(
            "(el,key) => [...el.options].findIndex(o => o.value === key)", key
        )
        assert index > 0
        picker.focus()
        page.keyboard.press("Home")
        for _ in range(index):
            page.keyboard.press("ArrowDown")
        expect(picker).to_have_value(key)
        page.keyboard.press("Tab")
        button = page.locator(".patient-workspace-select button[type=submit]")
    else:
        expect(picker).to_be_hidden()
        inside = page.locator(f'button[name="tab"][value="{key}"]')
        more = page.locator(".patient-workspace-more", has=inside)
        tabs.first.focus()
        for _ in range(tabs.count() + 1):
            if target.evaluate("el => el === document.activeElement"):
                break
            if more.count() and more.evaluate(
                "el => !el.open && el.firstElementChild === document.activeElement"
            ):
                page.keyboard.press("Space")
                expect(target).to_be_visible()
            page.keyboard.press("Tab")
        button = target
    expect(button).to_be_focused()
    assert button.evaluate(
        """el => {
          const style = getComputedStyle(el);
          return style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 2;
        }"""
    )
    submit(page, button, keyboard=True)
    expect(target).to_have_attribute("aria-current", "page")
    expect(picker).to_have_value(key)


def populated_plan(page: Page) -> Locator:
    """The synthetic return plan has one real action, never an empty-state row."""
    rows = page.locator("[data-workspace-plan] tbody tr")
    expect(rows).to_have_count(1)
    expect(rows.locator('th[scope="row"]')).to_be_visible()
    expect(rows.locator("td")).to_have_count(2)
    return rows


def long_conversation(page: Page) -> Locator:
    """Stress the translated action name without putting a message body in the chart."""
    rows = page.locator('[aria-labelledby="workspace-messages-caption"] tbody tr')
    expect(rows).to_have_count(1)
    label = rows.locator("button .visually-hidden")
    expect(label).to_have_count(1)
    assert label.evaluate(
        """el => {
          const name = el.textContent.trim();
          if (!name.length) return false;
          el.textContent = ' ' + Array(12).fill(name).join(' · ');
          return el.textContent.trim().length >= 256;
        }"""
    )
    assert rows.evaluate("row => row.scrollWidth <= row.clientWidth")
    return rows


def palette_returns_to_section(page: Page, key: str, width: int) -> None:
    """Escape restores the actual opener, including the native phone select."""
    opener = (
        page.locator("#patient-workspace-section") if width < 768 else reveal(page, key)
    )
    opener.focus()
    handle = opener.element_handle()
    page.keyboard.press("Control+k")
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_count(1)
    page.keyboard.press("Escape")
    if dialog.count():
        page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    assert handle.evaluate("node => node === document.activeElement")
