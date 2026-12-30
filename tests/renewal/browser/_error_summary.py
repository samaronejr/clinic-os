"""The keyboard's way from the summary of a refused form back to the work.

These checks press keys and look. They never move the focus or change the page
themselves, so they find what a person finds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from playwright.sync_api import expect

from renewal.browser._page_wait import await_autofocus, evaluate_js

if TYPE_CHECKING:
    from collections.abc import Sequence

    from playwright.sync_api import Locator, Page

SUMMARY: Final = "[data-focus-error]"
MAX_STOPS: Final = 80
LINE_PX: Final = 24


def assert_summary_leads_on(page: Page, fields: Sequence[str], first: Locator) -> None:
    """The summary has the focus, in the window; Tab visits its links, then the form.

    The page itself puts the focus there. The summary holds one link for each
    id in ``fields``, in that order, and the Tab after the last one reaches
    ``first``.
    """
    summary = page.locator(SUMMARY)
    expect(summary).to_be_visible()
    await_autofocus(summary)
    box = evaluate_js(
        summary,
        """(summary) => {
          const {top, bottom} = summary.getBoundingClientRect();
          return {top, bottom, window: innerHeight};
        }""",
    )
    # A person sees where it starts, or it fills the window. Firefox does not
    # scroll to a focused box while part of it shows.
    starts_in_view = -LINE_PX <= box["top"] <= box["window"] - LINE_PX
    assert starts_in_view or box["top"] < 0 < box["window"] < box["bottom"], box
    links = summary.get_by_role("link")
    expect(links).to_have_count(len(fields))
    for link, field in zip(links.all(), fields, strict=True):
        page.keyboard.press("Tab")
        expect(link).to_be_focused()
        expect(link).to_have_attribute("href", f"#{field}")
    page.keyboard.press("Tab")
    expect(first).to_be_focused()


def assert_links_reach_fields(page: Page, fields: Sequence[str]) -> None:
    """Enter on a link reaches its field; Shift+Tab leads back to the link before.

    Starts in the form, after the summary, and ends in the first of ``fields``.
    """
    links = page.locator(SUMMARY).get_by_role("link").all()
    for link, field in reversed([*zip(links, fields, strict=True)]):
        for _ in range(MAX_STOPS):
            page.keyboard.press("Shift+Tab")
            if evaluate_js(link, "(link) => link === document.activeElement"):
                break
        expect(link).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator(f"#{field}")).to_be_focused()
