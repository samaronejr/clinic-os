"""Locale boundaries preserve identifiers, native values, UTC and strict parsing."""

import ast
import re
import struct
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from apps.identity.forms import ClinicAuthenticationForm
from apps.identity.templatetags.clinic_locale import (
    appointment_label,
    brl,
    clinic_minute,
    metric_value,
)
from apps.intake.forms import PatientCreateForm, PatientSearchForm
from apps.intake.models import Patient
from apps.intake.services import PatientSearchPage
from apps.intake.views import _results_status
from apps.scheduling.appointment_forms import AppointmentCancelForm, LocalMinuteField
from apps.scheduling.models import Appointment
from apps.scheduling.timezones import LocalTimeValueError, parse_local_minute
from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Field
from django.http import QueryDict
from django.template.loader import get_template, render_to_string
from django.utils.translation import gettext, override

KEY = UUID(int=8801)


def test_default_locale_preserves_storage_and_numeric_settings() -> None:
    assert settings.LANGUAGE_CODE == "pt-br"
    assert settings.USE_I18N
    assert settings.USE_TZ
    assert settings.TIME_ZONE == "UTC"
    assert not settings.USE_THOUSAND_SEPARATOR
    assert dict(settings.LANGUAGES).keys() == {"pt-br"}


@pytest.mark.parametrize("value", ["1988-03-12", "12/03/1988"])
def test_patient_form_round_trips_diacritics_and_native_date(value: str) -> None:
    data = QueryDict(mutable=True)
    data.update(
        {
            "full_name": "João da Conceição",
            "birth_date": value,
            "idempotency_key": str(KEY),
        }
    )
    form = PatientCreateForm(data)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["birth_date"] == date(1988, 3, 12)
    field = Patient._meta.get_field("full_name")
    assert isinstance(field, Field)
    assert (
        field.clean("Joa\u0303o da Conceic\u0327a\u0303o", None) == "João da Conceição"
    )
    assert form.cleaned_data["idempotency_key"] == KEY
    unbound = PatientCreateForm()
    unbound.initial["birth_date"] = form.cleaned_data["birth_date"]
    assert 'value="1988-03-12"' in str(unbound["birth_date"])


@pytest.mark.parametrize("value", ["31/02/2030", "2030-13-01", "12/31/2030"])
def test_invalid_dates_keep_error_code_and_localized_shipped_copy(value: str) -> None:
    field = PatientCreateForm().fields["birth_date"]
    with pytest.raises(ValidationError) as caught:
        field.clean(value)
    assert caught.value.code == "invalid"
    messages = caught.value.messages
    assert messages == [gettext("Enter a valid date.")]
    with override("en"):
        assert messages != [gettext("Enter a valid date.")]


def test_local_minute_display_never_reinterprets_the_clinic_zone() -> None:
    instant = parse_local_minute("2031-01-02T23:30", "America/Sao_Paulo")
    assert instant == datetime(2031, 1, 3, 2, 30, tzinfo=UTC)
    assert clinic_minute("2031-01-02T23:30") == "02/01/2031 23:30"
    assert LocalMinuteField().clean("2031-01-02T23:30") == "2031-01-02T23:30"
    with pytest.raises(ValidationError) as caught:
        LocalMinuteField().clean("02/01/2031 23:30")
    assert caught.value.code == "invalid"


@pytest.mark.parametrize("value", ["2031-03-09T02:30", "2031-11-02T01:30"])
def test_dst_gap_and_fold_are_still_rejected(value: str) -> None:
    with pytest.raises(LocalTimeValueError):
        parse_local_minute(value, "America/New_York")


def test_brl_examples_keep_decimal_precision_and_existing_input_contract() -> None:
    field = forms.DecimalField(localize=True, decimal_places=2)
    assert field.clean("1234,56") == Decimal("1234.56")
    assert field.clean("1234.56") == Decimal("1234.56")
    assert brl(field.clean("1234,56")) == "R$ 1.234,56"
    assert brl(Decimal("0.10")) == "R$ 0,10"
    # Governed report values keep their exact digits in the pt-BR format.
    assert metric_value("0.00", "percent") == "0,00"
    assert metric_value("1234.50", "seconds") == "1.234,50"
    assert metric_value("123456", "minor") == "R$ 1.234,56"
    assert field.widget.format_value(Decimal("1234.56")) == "1234,56"
    assert field.clean(field.widget.format_value(Decimal("1234.56"))) == Decimal(
        "1234.56"
    )


@pytest.mark.parametrize("value", ["1,234.56", "1.234,56", "1,23,4", "R$ 12,00"])
def test_mixed_or_decorated_numeric_input_is_not_silently_reinterpreted(
    value: str,
) -> None:
    with pytest.raises(ValidationError) as caught:
        forms.DecimalField(localize=True, decimal_places=2).clean(value)
    assert caught.value.code == "invalid"
    assert caught.value.messages == [gettext("Enter a number.")]


def test_cancellation_labels_change_but_persisted_values_do_not() -> None:
    form = AppointmentCancelForm()
    field = form.fields["reason"]
    assert isinstance(field, forms.ChoiceField)
    choices = dict(cast("list[tuple[str, str]]", field.choices))
    assert set(choices) == {
        "patient_request",
        "clinic_request",
        "practitioner_unavailable",
        "duplicate",
        "other",
    }
    for reason in Appointment.CancellationReason:
        assert field.clean(reason.value) == reason.value
        assert str(choices[reason.value]) == appointment_label(reason.value)
        assert str(choices[reason.value]) != reason.label
    # D-9 widening: persisted values stay English; every one has a pt-BR label.
    assert Appointment.Status.values == [
        "scheduled",
        "cancelled",
        "requested",
        "held",
        "arrived",
        "in_progress",
        "completed",
        "expired",
        "no_show",
    ]
    for status in Appointment.Status:
        assert appointment_label(status.value) != status.label
    assert appointment_label("scheduled") == "Agendada"


def test_all_delivered_templates_compile_and_auth_labels_use_the_catalog() -> None:
    for path in (settings.BASE_DIR / "templates").rglob("*.html"):
        get_template(str(path.relative_to(settings.BASE_DIR / "templates")))
    form = ClinicAuthenticationForm()
    html = render_to_string("identity/login.html", {"form": form})
    assert '<html lang="pt-br">' in html
    assert str(form.fields["password"].label) == gettext("Password")
    assert gettext("Sign in to Clinic OS") in html
    with override("en"):
        assert gettext("Sign in to Clinic OS") not in html


@pytest.mark.parametrize("total", [1, 2, 31])
def test_localized_result_counts_keep_machine_values(total: int) -> None:
    results = PatientSearchPage(items=(), page=1, total=total, page_count=1)
    status = _results_status(results, "Marina")
    html = render_to_string(
        "intake/partials/patient_results.html",
        {"results": results, "status": status, "form": PatientSearchForm()},
    )
    assert str(total) in status
    assert status in html
    assert "matching patient" not in html
    assert "Página 1 de 1." in html
    assert ("pacientes" in status) is (total > 1)


def test_empty_result_status_names_the_escaped_term() -> None:
    results = PatientSearchPage(items=(), page=1, total=0, page_count=0)
    status = _results_status(results, "Zé <b>")
    html = render_to_string(
        "intake/partials/patient_results.html",
        {"results": results, "status": status, "form": PatientSearchForm()},
    )
    assert "Zé <b>" in status
    assert "Zé &lt;b&gt;" in html
    assert "<b>" not in html
    assert "matching patient" not in html


CATALOGUE = settings.BASE_DIR / "locale" / "pt_BR" / "LC_MESSAGES" / "django"
_GETTEXT = "django.utils.translation"
# The source-string parameters of each function, in positional order.
_SIGNATURES = {
    "gettext": ("message",),
    "gettext_lazy": ("message",),
    "gettext_noop": ("message",),
    "pgettext": ("context", "message"),
    "pgettext_lazy": ("context", "message"),
    "ngettext": ("singular", "plural"),
    "ngettext_lazy": ("singular", "plural"),
}
# Calls whose message is not a literal, by module, with why each is acceptable.
# A new one fails here until someone checks where its strings come from.
_NOOP = "strings marked with gettext_noop or pgettext, which the walk checks"
_PARTLY = "some strings are marked and checked; the others the walk cannot see"
_PLAIN = "plain string constants the walk cannot see"
_LABELS = "model, choice or metric labels the walk cannot see"
_TITLES = (
    "calculator titles: four are English msgids with a translation; "
    "PHQ-9 and GAD-7 keep their standard names"
)
_INDIRECT: dict[str, tuple[str, set[str]]] = {
    "ai/agent_presenter.py": (
        _PARTLY,
        {"STATE_LABELS[proposal.state]", "effect"},
    ),
    "ai/care_views.py": (
        _NOOP,
        {
            "KIND_LABELS[item.kind]",
            "KIND_LABELS[items[outcome.item_id].record.kind]",
            "REASON_LABELS[item.reason_code]",
            "REFUSAL_LABEL",
            "STATE_LABELS[item.state]",
            "STATE_LABELS[outcome.state]",
        },
    ),
    "ai/front_desk.py": (
        _NOOP,
        {
            "BOOKED",
            "CHALLENGE",
            "CONFIRM_OFFER",
            "DISCLOSURE",
            "GREETING",
            "HUMAN",
            "NEW_OFFER",
            "NEXT_APPOINTMENT",
            "NOT_BOOKED if ctx.offered_appointment is None else KEPT",
            "NOT_VERIFIED",
            "NO_SLOTS",
            "OFFER",
            "RETRY",
            "TAKEN",
            "UNKNOWN",
            "VERIFIED",
            "reply",
        },
    ),
    "ai/front_desk_views.py": (
        _NOOP,
        {
            "ARTICLE_INPUT",
            "CONFLICT",
            "REASON_LABELS[row.reason]",
            "STATE_LABELS[article.state]",
            "TOPIC_LABELS[article.topic]",
            "TOPIC_LABELS[topic]",
        },
    ),
    "analytics/forms.py": (
        _LABELS,
        {"metric.label"},
    ),
    "billing/finance_views.py": (
        _PLAIN,
        {"DENIED", "REFUSED", "STEP_UP", "SUCCESS", "UNAVAILABLE"},
    ),
    "billing/fiscal_presentation.py": (
        _PLAIN,
        {
            "'NFS-e rehearsal (not a tax invoice)' if self.rehearsal else 'NFS-e'",
            "LABELS[self.status]",
        },
    ),
    "core/command_search.py": (
        _NOOP,
        {"GROUP_PATIENTS", "GROUP_VIEWS", "group"},
    ),
    "core/navigation.py": (
        _NOOP,
        {"label_msgid", "self.label_msgid"},
    ),
    "core/saved_views.py": (
        _NOOP,
        {"view"},
    ),
    "ehr/pack_forms.py": (
        _PARTLY,
        {"spec.label", "spec.unit", "v"},
    ),
    "ehr/pack_views.py": (
        _TITLES,
        {"definition.title"},
    ),
    "ehr/views.py": (
        _LABELS,
        {"label"},
    ),
    "ehr/workspace_presenter.py": (
        _NOOP,
        {"ACTION_KIND_LABELS[action.kind]"},
    ),
    "intake/views.py": (
        _PARTLY,
        {"flash", "message"},
    ),
    "scheduling/agenda_board_presenter.py": (
        _NOOP,
        {"VIEW_LABELS[key]", "VIEW_LABELS[view]"},
    ),
    "scheduling/appointment_forms.py": (
        _LABELS,
        {"str(reason.label)"},
    ),
    "website/guides.py": (
        _PARTLY,
        {"self.source", "self.text"},
    ),
    "website/views.py": (
        _NOOP,
        {
            "COMPONENTS[key]",
            "IMPACTS[incident.impact]",
            "IMPACTS[worst]",
            "MESSAGES[update.state]",
            "STATES[update.state]",
            "label",
        },
    ),
    "workflows/coordination_views.py": (
        _PARTLY,
        {"CONFLICT", "COVERAGE_INPUT", "ROLE_LABELS[role]", "label"},
    ),
    "workflows/designer.py": (
        _LABELS,
        {"WorkflowDefinitionVersion.State(definition.state).label"},
    ),
    "workflows/designer_forms.py": (
        _LABELS,
        {"metric.label"},
    ),
    "workflows/inbox.py": (
        _NOOP,
        {"_FEEDS[kind].label"},
    ),
    "workflows/urgent.py": (
        _NOOP,
        {"NO_COVERAGE", "WEEKDAY_LABELS[day]"},
    ),
}


def _po_fields(block: str) -> dict[str, str]:
    """Join one .po block into its keywords; a fuzzy block is not compiled."""
    fields: dict[str, str] = {}
    name = ""
    for line in block.splitlines():
        if line.startswith("#,") and "fuzzy" in line:
            return {}
        if line.startswith('"'):
            fields[name] += ast.literal_eval(line)
        elif line.startswith("msg"):
            name, _, quoted = line.partition(" ")
            fields[name] = ast.literal_eval(quoted)
    return fields


def _po_catalogue() -> dict[str, str]:
    """Compile django.po in memory, keyed and valued as a .mo file stores it."""
    entries: dict[str, str] = {}
    for block in CATALOGUE.with_suffix(".po").read_text("utf-8").split("\n\n"):
        fields = _po_fields(block)
        if "msgid" not in fields:
            continue
        original = fields["msgid"]
        if "msgctxt" in fields:
            original = f"{fields['msgctxt']}\x04{original}"
        if "msgid_plural" in fields:
            original = f"{original}\x00{fields['msgid_plural']}"
        translation = "\x00".join(
            fields[name] for name in sorted(fields) if name.startswith("msgstr")
        )
        if translation.strip("\x00"):
            entries[original] = translation
    return entries


def _mo_catalogue() -> dict[str, str]:
    """Read every original and translation from the committed django.mo."""
    data = CATALOGUE.with_suffix(".mo").read_bytes()
    magic, _, count, originals, translations = struct.unpack_from("<5I", data)
    assert magic == 0x950412DE

    def text(table: int, index: int) -> str:
        length, offset = struct.unpack_from("<2I", data, table + 8 * index)
        return data[offset : offset + length].decode("utf-8")

    return {text(originals, i): text(translations, i) for i in range(count)}


def _qualified(node: ast.expr, imports: dict[str, str]) -> str:
    """Return the dotted import path a name or attribute chain refers to."""
    if isinstance(node, ast.Name):
        return imports.get(node.id, "")
    if isinstance(node, ast.Attribute):
        base = _qualified(node.value, imports)
        return f"{base}.{node.attr}" if base else ""
    return ""


def _imports(tree: ast.Module) -> dict[str, str]:
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                imports[alias.asname or top] = alias.name if alias.asname else top
    return imports


def _translation_function(node: ast.expr, imports: dict[str, str]) -> str:
    module, _, name = _qualified(node, imports).rpartition(".")
    return name if module == _GETTEXT and name in _SIGNATURES else ""


def _source_strings(path: Path) -> tuple[set[str], set[str]]:
    """Return the literal catalogue keys and the indirect uses in one module."""
    tree = ast.parse(path.read_text("utf-8"))
    imports = _imports(tree)
    literals: set[str] = set()
    indirect: set[str] = set()
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    for call in calls:
        function = _translation_function(call.func, imports)
        if not function:
            continue
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        sources = [
            keywords.get(name, call.args[index] if index < len(call.args) else None)
            for index, name in enumerate(_SIGNATURES[function])
        ]
        strings = [
            source.value
            for source in sources
            if isinstance(source, ast.Constant) and isinstance(source.value, str)
        ]
        if len(strings) == len(sources):
            joiner = "\x04" if function.startswith("p") else "\x00"
            literals.add(joiner.join(strings))
        else:
            indirect.add(", ".join(ast.unparse(s) for s in sources if s is not None))
    # A function handed on uncalled (map(gettext, ...)) hides its messages too.
    called = {call.func for call in calls}
    indirect.update(
        function
        for node in ast.walk(tree)
        if isinstance(node, ast.Name | ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node not in called
        and (function := _translation_function(node, imports))
    )
    return literals, indirect


def test_every_literal_python_message_has_a_translation() -> None:
    catalogue = _po_catalogue()
    apps = settings.BASE_DIR / "apps"
    missing: set[str] = set()
    indirect: dict[str, set[str]] = {}
    for path in apps.rglob("*.py"):
        relative = path.relative_to(apps)
        if {"migrations", "management"} & set(relative.parts):
            continue
        literals, uses = _source_strings(path)
        missing |= {
            key
            for key in literals
            if key not in catalogue or "" in catalogue[key].split("\x00")
        }
        if uses:
            indirect[relative.as_posix()] = uses
    assert not missing, f"{len(missing)} untranslated: {sorted(missing)}"
    assert indirect == {module: uses for module, (_, uses) in _INDIRECT.items()}


def test_translations_carry_no_internal_names() -> None:
    forbidden = ("Clinic OS", "BLOCKED", "EG-", "SHA-256", "America/")
    timezone_message = "Enter a valid IANA timezone."
    offenders = []
    for key, text in _po_catalogue().items():
        # The one message that shows a user how to type a time zone.
        scanned = (
            text.replace("America/Sao_Paulo", "") if key == timezone_message else text
        )
        if key and any(word in scanned for word in forbidden):
            offenders.append(text)
    assert not offenders, f"{len(offenders)} translations: {offenders}"


def test_compiled_catalogue_matches_its_source() -> None:
    source = _po_catalogue()
    compiled = _mo_catalogue()
    stale = {
        original
        for original in source.keys() | compiled.keys()
        if source.get(original) != compiled.get(original)
    }
    assert not stale, f"recompile django.mo: {sorted(map(repr, stale))}"


def test_templates_show_one_product_name() -> None:
    # A msgid keeps the old name, so translation tags are removed before the scan.
    tagged = re.compile(
        r"\{%\s*blocktrans.*?\{%\s*endblocktrans(?:late)?\s*%\}"
        r"|\{%\s*trans(?:late)?\s.*?%\}"
        r"|_\(\"[^\"]*\"\)",
        re.DOTALL,
    )
    # Plan items 3 and 8 remove their own exceptions: item 8 base.html, item 3
    # the two showcase files.
    pending = {
        "base.html",
        "identity/showcase.html",
        "identity/showcase/primitive_extra.html",
    }
    root = settings.BASE_DIR / "templates"
    offenders = sorted(
        name
        for path in root.rglob("*")
        if path.suffix in {".html", ".txt"}
        and (name := path.relative_to(root).as_posix()) not in pending
        and "Clinic OS" in tagged.sub("", path.read_text("utf-8"))
    )
    assert not offenders, f"{len(offenders)} templates: {offenders}"
