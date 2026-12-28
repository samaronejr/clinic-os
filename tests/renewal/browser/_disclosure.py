"""Open the native disclosure around a form, as a person does."""

from __future__ import annotations

from typing import TYPE_CHECKING

from playwright.sync_api import expect

if TYPE_CHECKING:
    from playwright.sync_api import Locator


def open_form(form: Locator) -> Locator:
    """Press the summary of the closed disclosure that holds ``form``."""
    expect(form).to_be_hidden()
    form.locator("xpath=ancestor::details[1]/summary").click()
    expect(form).to_be_visible()
    return form
