"""Retain exact client exceptions without recording credential material."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final
from urllib.parse import urljoin, urlsplit

from renewal.browser.engines import watch_page_errors

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import ConsoleMessage, Page, Response

REFUSED_LINE: Final = (
    "Failed to load resource: the server responded with a status of 403 (Forbidden)"
)
ASSERT_PATH: Final = "/auth/passkey/assert/finish/"
CLIENT_OBSERVER = """
document.addEventListener("clinic:passkey-failure", function (event) {
  console.debug("PASSKEY_FAILURE:" + JSON.stringify(event.detail));
});
if (navigator.credentials) {
  ["create", "get"].forEach(function (method) {
    var original = navigator.credentials[method];
    if (typeof original !== "function") return;
    navigator.credentials[method] = async function () {
      var pending = original.apply(this, arguments);
      console.debug("PASSKEY_PENDING:" + method);
      var credential = await pending;
      if (method === "create") {
        console.debug("PASSKEY_ALGORITHM:" +
          credential.response.getPublicKeyAlgorithm());
      }
      return credential;
    };
  });
}
"""


def _record_console(
    message: ConsoleMessage,
    *,
    console: list[dict[str, str]],
    failures: list[dict[str, object]],
) -> None:
    if message.text.startswith("PASSKEY_FAILURE:"):
        failures.append(json.loads(message.text.removeprefix("PASSKEY_FAILURE:")))
    if message.type == "error" or message.text.startswith("PASSKEY_"):
        console.append(
            {
                "type": message.type,
                "text": message.text,
                "url": message.location.get("url", ""),
            }
        )


class _RefusedTickets:
    """The live tickets this page asked for after a passkey and was refused.

    The ticket accepts only TOTP as the second factor. Each refusal explains one
    console line of its own address; the page may leave before one arrives.
    """

    def __init__(self, page: Page) -> None:
        self.page = page
        self.passkey = False
        self.unexplained: Counter[str] = Counter()

    def record(self, response: Response) -> None:
        if response.status == 200 and urlsplit(response.url).path == ASSERT_PATH:
            self.passkey = True
        # A failed CSRF check or a lost session also ends in a 403, but in a page.
        if (
            self.passkey
            and response.status == 403
            and response.request.method == "POST"
            and response.url == urljoin(self.page.url, "/rt/stream")
            and response.headers.get("content-type", "") == "application/json"
        ):
            self.unexplained[response.url] += 1

    def explain(self, message: dict[str, str]) -> bool:
        if message["text"] != REFUSED_LINE or not self.unexplained[message["url"]]:
            return False
        self.unexplained[message["url"]] -= 1
        return True


@contextmanager
def client_evidence(
    page: Page,
    root: Path,
    *,
    expected_denial: bool,
    expected_abort: bool,
) -> Iterator[None]:
    """Fail with the caught native exception, not just a missing finish timeout."""
    console: list[dict[str, str]] = []
    failures: list[dict[str, object]] = []
    page_errors: list[str] = []
    denied_urls: set[str] = set()
    tickets = _RefusedTickets(page)
    policies: list[dict[str, str]] = []
    page.add_init_script(CLIENT_OBSERVER)
    watch_page_errors(page, page_errors)

    def record_response(response: Response) -> None:
        if (
            expected_denial
            and response.status == 403
            and urlsplit(response.url).path == ASSERT_PATH
        ):
            denied_urls.add(response.url)
        if response.request.resource_type == "document":
            policies.append(
                {
                    "path": urlsplit(response.url).path,
                    "csp": response.headers.get("content-security-policy", ""),
                    "permissions_policy": response.headers.get(
                        "permissions-policy", ""
                    ),
                }
            )

    page.on(
        "console",
        lambda message: _record_console(message, console=console, failures=failures),
    )
    page.on("response", record_response)
    page.on("response", tickets.record)
    try:
        yield
    finally:
        unexpected = list(page_errors)
        for failure in failures:
            if (
                expected_abort
                and failure["name"] == "AbortError"
                and failure["aborted"] is True
            ):
                continue
            if (
                denied_urls
                and failure["name"] == "Error"
                and failure["message"] == "passkey_denied"
            ):
                continue
            unexpected.append(f"{failure['name']}: {failure['message']}")
        for message in console:
            if message["type"] != "error":
                continue
            if tickets.explain(message) or (
                message["url"] in denied_urls
                and "the server responded with a status of 403" in message["text"]
            ):
                continue
            unexpected.append(message["text"])
        (root / "client-events.json").write_text(
            json.dumps(
                {
                    "console": console,
                    "page_errors": page_errors,
                    "credential_failures": failures,
                    "response_policies": policies,
                    "unexpected": unexpected,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        assert not unexpected, unexpected
