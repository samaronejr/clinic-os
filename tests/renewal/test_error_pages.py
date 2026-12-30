"""What a refusal or an error page says, and where it leads."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Final

import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.utils.translation import gettext

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from django.test import Client

HOME: Final = [("/", "Go to the home page")]
PAGES: Final = {
    "400.html": (
        "Invalid request",
        "Return to the previous page and try again.",
        HOME,
    ),
    "403.html": (
        "Access unavailable",
        "Sign in with an authorized clinic account. If the problem continues,"
        " contact the clinic administrator.",
        [("/auth/login/", "Sign in")],
    ),
    "403_csrf.html": (
        "Reload this page",
        "This submission could not be verified. Reload the form and try again.",
        [],
    ),
    "404.html": (
        "Page unavailable",
        "Return to the previous page and check the selected item.",
        HOME,
    ),
    "500.html": (
        "Service temporarily unavailable",
        "Try again shortly. Before repeating a registration or booking, check"
        " whether it was saved.",
        HOME,
    ),
}


@pytest.mark.parametrize("name", list(PAGES))
def test_an_error_page_has_a_title_a_sentence_and_one_way_on(name: str) -> None:
    title, sentence, links = PAGES[name]
    page = render_to_string(name, request=RequestFactory().get("/synthetic/"))
    main = html.unescape(page[page.index("<main") : page.index("</main>")])

    assert f"<h1>{gettext(title)}</h1>" in main
    assert f"<p>{gettext(sentence)}</p>" in main
    assert re.findall(r'<a class="button" href="([^"]*)">([^<]*)</a>', main) == [
        (address, gettext(label)) for address, label in links
    ]
    assert main.count("<a ") == len(links)
    assert "<form" not in main


@pytest.mark.django_db
def test_the_server_error_page_asks_the_database_nothing(
    django_assert_num_queries: Callable[[int], AbstractContextManager[object]],
) -> None:
    # Django renders it without a request, whatever has just broken.
    with django_assert_num_queries(0):
        page = render_to_string("500.html")

    assert gettext("Service temporarily unavailable") in page


def test_the_home_page_answers_a_person_who_is_not_signed_in(
    no_db_client: Client,
) -> None:
    # It reads nothing. Only a connection that is already open costs a statement:
    # the request clears the identity of whoever used that connection before.
    assert no_db_client.get("/").status_code == 200
