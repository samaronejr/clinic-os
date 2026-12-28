"""DB-free check of the realtime journey's error watch: one refusal passes, no more."""

from __future__ import annotations

from typing import Any, Final
from unittest.mock import MagicMock, create_autospec

import pytest
from playwright.sync_api import ConsoleMessage, Page, Request, Response

from renewal.browser import test_realtime as realtime

SITE: Final = "https://clinic.invalid"
TODAY: Final = "/clinics/synthetic/today/"
AGENDA: Final = "/scheduling/clinics/synthetic/agenda/day/2035-08-12/1/"
TASKS: Final = "/clinics/synthetic/tasks/"
LIVE: Final = "/rt/stream"
JSON: Final = "application/json"
PAGE: Final = "text/html; charset=utf-8"


def _watched(place: str) -> tuple[Any, list[str], list[str]]:
    """Put the journey's own watch on a stand-in for a page at ``place``."""
    context = MagicMock()
    context.browser.browser_type.name = "chromium"
    page = create_autospec(Page, instance=True, url=SITE + place, context=context)
    errors: list[str] = []
    refusals: list[str] = []
    realtime._watch(page, errors, refusals)
    return page, errors, refusals


def _log(page: Any, status: str, address: str = LIVE) -> str:  # noqa: ANN401
    """Log a failed request as Chromium and WebKit do."""
    line = f"Failed to load resource: the server responded with a status of {status}"
    location = {"url": SITE + address, "lineNumber": 0, "columnNumber": 0}
    message = create_autospec(
        ConsoleMessage, instance=True, type="error", text=line, location=location
    )
    _tell(page, "console", message)
    return line


def _answer(page: Any, method: str, status: int, kind: str) -> None:  # noqa: ANN401
    """Let the live address answer the page."""
    request = create_autospec(Request, instance=True, method=method, url=SITE + LIVE)
    response = create_autospec(
        Response,
        instance=True,
        url=SITE + LIVE,
        status=status,
        headers={"content-type": kind},
        request=request,
    )
    _tell(page, "response", response)


def _tell(page: Any, event: str, seen: object) -> None:  # noqa: ANN401
    for listener in page.on.call_args_list:
        if listener.args[0] == event:
            listener.args[1](seen)


@pytest.mark.parametrize("place", [TODAY, AGENDA])
def test_a_refused_ticket_on_the_physicians_live_pages_is_counted(place: str) -> None:
    page, errors, refusals = _watched(place)

    _answer(page, "POST", 403, JSON)
    _log(page, "403 (Forbidden)")

    assert (errors, refusals) == ([], [place])


@pytest.mark.parametrize(
    ("place", "status", "address"),
    [
        (TODAY, "500 (Internal Server Error)", LIVE),
        (TODAY, "503 (Service Unavailable)", LIVE),
        (AGENDA, "500 (Internal Server Error)", LIVE),
        (TASKS, "403 (Forbidden)", LIVE),
        (TODAY, "403 (Forbidden)", TODAY),
    ],
)
def test_every_other_failure_in_the_console_is_an_error(
    place: str, status: str, address: str
) -> None:
    page, errors, refusals = _watched(place)

    line = _log(page, status, address)

    assert (errors, refusals) == ([line], [])


@pytest.mark.parametrize(
    ("place", "method", "status", "kind"),
    [
        (TODAY, "POST", 500, PAGE),
        (TODAY, "POST", 503, JSON),
        # A failed CSRF check or a lost session refuses with a page.
        (TODAY, "POST", 403, PAGE),
        # The stream itself refuses a ticket that was used before.
        (TODAY, "GET", 403, JSON),
        (AGENDA, "POST", 500, PAGE),
        (TASKS, "POST", 403, JSON),
    ],
)
def test_every_other_failed_answer_is_an_error_where_no_browser_logs_it(
    place: str, method: str, status: int, kind: str
) -> None:
    page, errors, refusals = _watched(place)

    _answer(page, method, status, kind)

    assert len(errors) == 1
    assert refusals == []
