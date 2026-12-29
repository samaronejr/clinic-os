"""The shared field and notice includes wire labels, hints, errors and tones."""

from __future__ import annotations

import re
from pathlib import Path

from django import forms
from django.template.loader import render_to_string


class _RegistrationForm(forms.Form):
    full_name = forms.CharField(label="Patient name", max_length=120)
    birth_date = forms.CharField(label="Birth date", required=False)


class _ContactForm(forms.Form):
    full_name = forms.CharField(label="Patient name", max_length=120)
    channel = forms.ChoiceField(
        label="Channel", choices=[("sms", "SMS")], widget=forms.RadioSelect
    )
    version = forms.IntegerField(widget=forms.HiddenInput)


def test_field_include_renders_label_control_hint_and_linked_errors() -> None:
    form = _RegistrationForm(data={"full_name": ""})
    assert not form.is_valid()

    html = render_to_string(
        "includes/field.html",
        {"field": form["full_name"], "hint": "As written on the identity document."},
    )

    assert '<div class="field field--error">' in html
    assert '<label for="id_full_name">Patient name</label>' in html
    assert 'aria-invalid="true"' in html
    assert '<p class="hint" id="id_full_name_hint">' in html
    assert '<div class="field-errors" id="id_full_name_error">' in html
    alert = render_to_string("includes/components/icon.html", {"name": "alert"})
    assert f'<p class="field-error">{alert}Este campo é obrigatório.</p>' in html
    assert "field-success" not in html


def test_field_include_renders_success_progress_and_custom_hint_id() -> None:
    form = _RegistrationForm(data={"full_name": "Marina Duarte Sampaio"})
    assert form.is_valid()

    html = render_to_string(
        "includes/field.html",
        {
            "field": form["birth_date"],
            "hint": "Use DD/MM/YYYY.",
            "hint_id": "birth-help",
            "success": "Format accepted.",
            "busy": True,
            "progress": "Checking the registry…",
        },
    )

    assert '<div class="field field--success" aria-busy="true">' in html
    assert '<p class="hint" id="birth-help">' in html
    assert (
        '<p class="field-progress" id="id_birth_date_progress" role="status">' in html
    )
    assert '<p class="field-success" id="id_birth_date_success">' in html
    assert "field-errors" not in html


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


def test_an_error_link_adds_no_colon_to_a_label_that_is_a_sentence() -> None:
    form = _ContactForm(data={})
    form.fields["full_name"].label = "I read the terms."

    html = render_to_string("includes/error_links.html", {"form": form})

    assert ">I read the terms. Este campo é obrigatório.</a>" in html
    assert ">Channel: Este campo é obrigatório.</a>" in html


def test_templates_write_their_labels_without_djangos_colon() -> None:
    templates = Path(__file__).resolve().parents[2] / "templates"
    assert [
        path.relative_to(templates).as_posix()
        for path in templates.rglob("*.html")
        if ".label_tag" in path.read_text(encoding="utf-8")
    ] == []


def test_a_summary_with_links_takes_the_focus_without_a_script() -> None:
    templates = Path(__file__).resolve().parents[2] / "templates"
    summary = re.compile(
        r'<([^<>]*data-focus-error[^<>]*)>(?:(?!data-focus-error).)*?"includes/error_link',
        re.DOTALL,
    )
    assert [
        path.relative_to(templates).as_posix()
        for path in sorted(templates.rglob("*.html"))
        for attributes in summary.findall(path.read_text(encoding="utf-8"))
        if "autofocus" not in attributes
    ] == []


def test_a_page_with_a_linked_summary_names_the_address_of_each_form() -> None:
    # A followed link stays in the address. A form without an action would send
    # it along, and the browser would focus that field instead of the summary.
    templates = Path(__file__).resolve().parents[2] / "templates"
    assert [
        f"{path.relative_to(templates).as_posix()}: {tag}"
        for path in sorted(templates.rglob("*.html"))
        if '"includes/error_link' in (html := path.read_text(encoding="utf-8"))
        for tag in re.findall(r"<form\b[^>]*>", html)
        if not re.search(r"\saction=", tag)
    ] == []


def test_notice_include_maps_tone_to_role_class_and_focus_target() -> None:
    error = render_to_string(
        "includes/notice.html",
        {
            "tone": "error",
            "title": "We could not save the patient",
            "message": "Fix the fields below.",
            "id": "summary",
            "focus": True,
        },
    )
    assert 'class="feedback feedback--error"' in error
    assert 'role="alert"' in error
    assert 'tabindex="-1" data-focus-error' in error
    assert "<h2>We could not save the patient</h2>" in error

    loading = render_to_string(
        "includes/notice.html",
        {"tone": "loading", "title": "Refreshing…", "heading": "h3"},
    )
    assert 'class="feedback"' in loading
    assert 'role="status"' in loading
    assert 'aria-busy="true"' in loading
    assert "<h3>Refreshing…</h3>" in loading

    success = render_to_string(
        "includes/notice.html", {"tone": "success", "message": "Booked for 14:30."}
    )
    assert 'class="feedback feedback--success"' in success
    assert "tabindex" not in success
    assert "<p>Booked for 14:30.</p>" in success
