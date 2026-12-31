"""Linked form errors target visible controls and preserve keyboard focus."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest
from apps.identity.forms import ClinicAuthenticationForm
from django import forms
from django.http import QueryDict
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test.html import Element, parse_html
from django.utils.translation import gettext

# The screens a person meets on the way in and out.
SPLIT_SCREENS: Final = (
    "login.html",
    "verify.html",
    "step_up.html",
    "enroll.html",
    "recovery.html",
    "recovery_codes.html",
    "logout.html",
)


class _ContactForm(forms.Form):
    full_name = forms.CharField(label="Patient name", max_length=120)
    channel = forms.ChoiceField(
        label="Channel", choices=[("sms", "SMS")], widget=forms.RadioSelect
    )
    version = forms.IntegerField(widget=forms.HiddenInput)


def test_error_links_lead_to_each_visible_control_with_an_error() -> None:
    form = _ContactForm(data={"full_name": "", "version": "abc"})
    form.add_error(None, "The contact changed.")

    html = render_to_string("includes/error_links.html", {"form": form})

    targets = re.findall(r'<a href="#([^"]*)">', html)
    assert targets == ["id_full_name", "id_channel_0"]
    controls = f"{form['full_name']}{form['channel']}"
    assert all(f'id="{target}"' in controls for target in targets)
    assert ">Patient name: Este campo é obrigatório.</a>" in html
    # Nobody can go to a hidden field, and a general error belongs to none.
    assert html.count("<p>") == len(targets)


def test_linked_summaries_and_post_destinations() -> None:
    templates = Path(__file__).resolve().parents[2] / "templates"
    auth = {f"identity/{name}" for name in (*SPLIT_SCREENS, "protected.html")}
    # Render every opening tag, including forms in mutually exclusive branches.
    values = dict.fromkeys(
        (
            "access_url",
            "action_url",
            "book_url",
            "contacts_url",
            "create_url",
            "list_url",
        ),
        "/submit/",
    )
    context = Context(
        {
            **values,
            "request": {"path": "/here/", "get_full_path": "/here/?day=1"},
            "clinic_id": uuid4(),
            "clinic": {"pk": uuid4()},
            "view": {"invoice_id": uuid4()},
        }
    )
    for path in templates.rglob("*.html"):
        source = path.read_text(encoding="utf-8")
        assert ".label_tag" not in source, path
        assert not re.search(
            r"<label\b[^>]*>(?:(?!</label>).)*:\s*</label>", source, re.DOTALL
        ), path
        links = list(
            re.finditer(
                r"""{%\s*include\s+['"]includes/error_links?\.html['"]""", source
            )
        )
        if not links and path.relative_to(templates).as_posix() not in auth:
            continue
        if path.name != "error_links.html":
            for link in links:
                # Start at the link, not at the very marker being tested.
                opening = source[: link.start()].rsplit("<div", 1)[-1].split(">", 1)[0]
                tag = Template("<div" + opening + "></div>").render(context)
                attrs = dict(parse_html(tag).attributes)
                assert attrs.get("role") == "alert", path
                assert attrs.get("tabindex") == "-1", path
                assert {"autofocus", "data-focus-error"} <= attrs.keys(), path
        for tag in re.findall(r"<form\b[^>]*>", source):
            form = Template("{% load i18n %}" + tag + "</form>").render(context)
            attrs = dict(parse_html(form).attributes)
            assert attrs.get("method") == "post", path
            action = attrs.get("action")
            assert action, (path, tag)
            assert action.startswith("/"), (path, tag)
            assert "#" not in action, (path, tag)


def _elements(root: Element) -> list[Element]:
    result = [root]
    for child in root.children:
        if isinstance(child, Element):
            result.extend(_elements(child))
    return result


@pytest.mark.parametrize("name", SPLIT_SCREENS)
def test_the_way_in_and_out_shares_one_layout(name: str) -> None:
    html = render_to_string(
        f"identity/{name}", {"clinic_id": uuid4(), "csrf_token": "synthetic"}
    )
    (shell,) = [
        node
        for node in _elements(parse_html(html))
        if node.name == "section"
        and dict(node.attributes).get("class") == "auth-shell auth-shell--split"
    ]
    motto = parse_html(
        f'<p class="auth-motto">{gettext("More time for what matters.")}</p>'
    )
    assert shell.count(motto) == 1
    assert shell.children[-1] == motto


def test_rendered_field_and_refused_login_are_keyboard_ready() -> None:
    form = _ContactForm(data={})
    field = render_to_string("includes/field.html", {"field": form["full_name"]})
    assert '<label for="id_full_name">Patient name</label>' in field
    login = ClinicAuthenticationForm(data=QueryDict())
    html = render_to_string(
        "identity/login.html", {"form": login, "csrf_token": "synthetic"}
    )
    (summary,) = [
        node
        for node in _elements(parse_html(html))
        if dict(node.attributes).get("id") == "auth-errors"
    ]
    assert {"autofocus", "data-focus-error"} <= dict(summary.attributes).keys()
    assert 'href="#id_username"' in str(summary)
    assert 'id="id_username"' in html


def test_an_error_link_adds_no_colon_to_a_label_that_is_a_sentence() -> None:
    form = _ContactForm(data={})
    form.fields["full_name"].label = "I read the terms."

    html = render_to_string("includes/error_links.html", {"form": form})

    assert ">I read the terms. Este campo é obrigatório.</a>" in html
    assert ">Channel: Este campo é obrigatório.</a>" in html
