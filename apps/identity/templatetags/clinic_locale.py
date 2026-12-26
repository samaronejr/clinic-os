"""Display-only formats: never use these helpers for persistence or parsing input."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django import template
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext, pgettext_lazy

register = template.Library()

APPOINTMENT_LABELS = {
    "scheduled": _("Scheduled"),
    "cancelled": _("Cancelled"),
    "requested": pgettext_lazy("appointment status", "Requested"),
    "held": pgettext_lazy("appointment status", "Held"),
    "arrived": pgettext_lazy("appointment status", "Arrived"),
    "in_progress": pgettext_lazy("appointment status", "In progress"),
    "completed": pgettext_lazy("appointment status", "Completed"),
    "expired": pgettext_lazy("appointment status", "Expired"),
    "no_show": pgettext_lazy("appointment status", "No-show"),
    "patient_request": _("Patient request"),
    "clinic_request": _("Clinic request"),
    "practitioner_unavailable": _("Practitioner unavailable"),
    "duplicate": _("Duplicate"),
    "other": _("Other"),
}
# The visit scale of DESIGN.md: the tone and the glyph of each stored status.
VISIT_LOOKS = {
    "requested": ("pending", "clock"),
    "held": ("pending", "clock"),
    "scheduled": ("neutral", "agenda"),
    "arrived": ("waiting", "clock"),
    "in_progress": ("active", "user"),
    "completed": ("done", "check"),
    "no_show": ("missed", "close"),
    "cancelled": ("off", "close"),
    "expired": ("neutral", "close"),
}


@dataclass(frozen=True, slots=True)
class VisitState:
    """How one state of a visit reads and looks on every screen."""

    word: str
    tone: str
    glyph: str


@register.simple_tag
def visit_state(status: str, *, late: bool = False) -> VisitState:
    """Return the one word, tone and glyph of a visit, late or as stored."""
    if late and status == "scheduled":
        return VisitState(pgettext("visit state", "Late"), "missed", "clock")
    tone, glyph = VISIT_LOOKS[status]
    return VisitState(appointment_label(status), tone, glyph)


@register.filter
def clinic_minute(value: str) -> str:
    """Format an already converted clinic-local ISO minute, without re-zoning."""
    minute = datetime.strptime(value, "%Y-%m-%dT%H:%M")  # noqa: DTZ007 - civil display only
    return str(date_format(minute, "SHORT_DATETIME_FORMAT"))


@register.filter
def appointment_label(value: str) -> str:
    """Translate the closed appointment vocabulary only at the display boundary."""
    return str(APPOINTMENT_LABELS[value])


@register.filter
def brl(value: Decimal) -> str:
    """Format a decimal amount in reais, without accepting user input or floats."""
    return "R$ " + number_format(value, decimal_pos=2, force_grouping=True)


@register.filter
def metric_value(value: str, unit: str) -> str:
    """Show an exact governed metric value in pt-BR; money metrics count centavos."""
    amount = Decimal(value)
    if unit == "minor":
        return brl(amount.scaleb(-2))
    return number_format(amount, force_grouping=True)


@register.simple_tag
def brl_example() -> str:
    """Synthetic format sample; there is no billing workflow in this release."""
    return brl(Decimal("1234.56"))
