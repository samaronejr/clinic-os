"""DB-free check of the passkey journey's evidence: one refusal passes, no more."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from unittest.mock import MagicMock, create_autospec

import pytest
from playwright.sync_api import ConsoleMessage, Page, Request, Response

from renewal.browser._passkey_client import ASSERT_PATH, REFUSED_LINE, client_evidence

if TYPE_CHECKING:
    from pathlib import Path

SITE: Final = "https://clinic.invalid"
LIVE: Final = "/rt/stream"
JSON: Final = "application/json"
PASSKEY: Final = (ASSERT_PATH, "POST", 200, JSON)
REFUSAL: Final = (LIVE, "POST", 403, JSON)


def _observe(
    root: Path, answers: list[tuple[str, str, int, str]], logged: list[tuple[str, str]]
) -> None:
    """Let a stand-in page receive ``answers`` and log ``logged`` as Chromium does."""
    context = MagicMock()
    context.browser.browser_type.name = "chromium"
    page: Any = create_autospec(
        Page, instance=True, url=SITE + "/scheduling/", context=context
    )

    def tell(event: str, seen: object) -> None:
        for listener in page.on.call_args_list:
            if listener.args[0] == event:
                listener.args[1](seen)

    with client_evidence(page, root, expected_denial=False, expected_abort=False):
        for address, method, status, kind in answers:
            request = create_autospec(
                Request, instance=True, method=method, resource_type="fetch"
            )
            tell(
                "response",
                create_autospec(
                    Response,
                    instance=True,
                    url=SITE + address,
                    status=status,
                    headers={"content-type": kind},
                    request=request,
                ),
            )
        for address, text in logged:
            tell(
                "console",
                create_autospec(
                    ConsoleMessage,
                    instance=True,
                    type="error",
                    text=text,
                    location={"url": SITE + address},
                ),
            )


def test_the_refused_ticket_after_a_passkey_is_expected(tmp_path: Path) -> None:
    _observe(tmp_path, [PASSKEY, REFUSAL], [(LIVE, REFUSED_LINE)])


@pytest.mark.parametrize(
    ("answers", "logged"),
    [
        ([PASSKEY, REFUSAL], [(LIVE, REFUSED_LINE), ("/clinics/", REFUSED_LINE)]),
        ([PASSKEY, REFUSAL], [(LIVE, REFUSED_LINE), (LIVE, REFUSED_LINE)]),
        ([PASSKEY, REFUSAL], [(LIVE + "?t=used", REFUSED_LINE)]),
        ([PASSKEY, REFUSAL], [(LIVE, REFUSED_LINE.replace("403", "500"))]),
        ([PASSKEY], [(LIVE, REFUSED_LINE)]),
        ([REFUSAL], [(LIVE, REFUSED_LINE)]),
        ([PASSKEY, (LIVE, "POST", 403, "text/html")], [(LIVE, REFUSED_LINE)]),
        ([PASSKEY, (LIVE, "POST", 503, JSON)], [(LIVE, REFUSED_LINE)]),
    ],
    ids=[
        "another-address",
        "more-than-asked",
        "the-stream",
        "another-status",
        "no-answer",
        "no-passkey",
        "a-refusal-page",
        "another-answer",
    ],
)
def test_every_other_failure_still_fails(
    tmp_path: Path,
    answers: list[tuple[str, str, int, str]],
    logged: list[tuple[str, str]],
) -> None:
    with pytest.raises(AssertionError, match="Failed to load resource"):
        _observe(tmp_path, answers, logged)
