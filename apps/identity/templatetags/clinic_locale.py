"""Display-only formats: never use these helpers for persistence or parsing input."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from django import template
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext, pgettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _

register = template.Library()

ZONE_LABELS = {
    "America/Sao_Paulo": _("Brasília time"),
    "America/Bahia": _("Brasília time"),
    "America/Fortaleza": _("Brasília time"),
    "America/Recife": _("Brasília time"),
    "America/Belem": _("Brasília time"),
    "America/Maceio": _("Brasília time"),
    "America/Araguaina": _("Brasília time"),
    "America/Manaus": _("Manaus time"),
    "America/Cuiaba": _("Cuiabá time"),
    "America/Rio_Branco": _("Acre time"),
    "America/Noronha": _("Fernando de Noronha time"),
}
GEOGRAPHIC_AREAS = frozenset(
    {
        "Africa",
        "America",
        "Antarctica",
        "Arctic",
        "Asia",
        "Atlantic",
        "Australia",
        "Europe",
        "Indian",
        "Pacific",
    }
)


@register.filter
def zone_label(value: str) -> str:
    """Name a clinic clock without exposing the picker or storage key."""
    if value in ZONE_LABELS:
        return str(ZONE_LABELS[value])
    # Offsets and aliases such as Etc/GMT+4 and US/Eastern have no city.
    if value.partition("/")[0] not in GEOGRAPHIC_AREAS:
        return gettext("Clinic time")
    city = value.rsplit("/", 1)[-1].replace("_", " ")
    return gettext("Local time (%(city)s)") % {"city": city}


@register.filter
def day_words(value: date | str) -> str:
    """Convert instants only; dates and clinic-local ISO minutes are civil."""
    if isinstance(value, datetime):
        day = timezone.localdate(value)
    elif isinstance(value, str):
        day = date.fromisoformat(value.partition("T")[0])
    else:
        day = value
    weekday = date_format(day, "l").partition("-")[0].lower()
    month = date_format(day, "F").lower()
    year = "" if day.year == timezone.localdate().year else f" de {day.year}"
    return f"{weekday}, {day.day} de {month}{year}"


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
