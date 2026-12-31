"""Native billing forms: exact BRL input and an explicit settlement attestation."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Final

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.core.forms import PatientBoundField

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

CENTAVOS: Final = 2
MAX_DIGITS: Final = 12
MIN_AMOUNT: Final = Decimal("0.01")


def amount_in_centavos(amount: Decimal) -> int:
    """Convert an exact decimal of reais into stored centavos, never rounding."""
    minor = amount.scaleb(CENTAVOS)
    if minor != minor.to_integral_value():
        message = "Informe no máximo dois decimais."
        raise ValidationError(message)
    return int(minor)


class ReaisField(forms.DecimalField):
    """Only remove thousands dots in an unambiguous Brazilian amount."""

    default_error_messages: ClassVar = {
        "min_value": _("Enter an amount of at least R$ 0.01.")
    }

    def clean(self, value: object) -> Decimal | None:
        """Preserve decimal precision and leave all other validation to Django."""
        if isinstance(value, str) and re.fullmatch(
            r"[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}", value.strip()
        ):
            value = value.replace(".", "")
        amount: Decimal | None = super().clean(value)
        return amount


class ChargeForm(forms.Form):
    """Open one draft charge for an enrolled patient of this clinic.

    The submission carries no operation key: the server names the operation
    from this session and these exact terms, so a resubmitted page - refresh,
    browser Back, double click - asks for the same charge instead of a second
    one. ``repeat_of`` is the opposite request, and the only way to ask for a
    genuinely second charge with the same patient and the same value: it names
    the charge this one deliberately repeats.
    """

    bound_field_class = PatientBoundField

    patient_id = forms.ChoiceField(label="Paciente", choices=[])
    amount = ReaisField(
        label="Valor em reais (R$)",
        max_digits=MAX_DIGITS,
        decimal_places=CENTAVOS,
        min_value=MIN_AMOUNT,
        localize=True,
        help_text="Use vírgula para os centavos, por exemplo 180,00.",
    )
    repeat_of = forms.UUIDField(widget=forms.HiddenInput(), required=False)

    def __init__(
        self,
        *args: object,
        patients: Sequence[tuple[UUID, str]] = (),
        **kwargs: object,
    ) -> None:
        """Bind the clinic's enrolled patients as the only allowed choices."""
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fields["patient_id"].choices = [  # type: ignore[attr-defined]
            ("", gettext("Choose a patient")),
            *((str(patient_id), name) for patient_id, name in patients),
        ]

    def clean_amount(self) -> int:
        """Return the exact integer centavos the service requires."""
        amount = self.cleaned_data["amount"]
        if not isinstance(amount, Decimal):  # pragma: no cover - field guarantees it
            message = "Informe um valor válido."
            raise ValidationError(message)
        return amount_in_centavos(amount)


class SettlementForm(forms.Form):
    """Attest one settlement that was verified outside this screen."""

    bound_field_class = PatientBoundField

    confirmation_reference = forms.UUIDField(
        label="Identificador da comprovação",
        error_messages={"invalid": _("Enter the complete proof identifier.")},
        help_text=(
            "Identificador da evidência guardada fora do sistema. "
            "Repetir o mesmo identificador devolve o mesmo recibo."
        ),
    )
    amount = ReaisField(
        label="Valor confirmado em reais (R$)",
        max_digits=MAX_DIGITS,
        decimal_places=CENTAVOS,
        min_value=MIN_AMOUNT,
        localize=True,
        help_text="Precisa ser igual ao valor da cobrança.",
    )
    attested = forms.BooleanField(
        label="Confirmo que verifiquei o pagamento fora deste sistema.",
        required=True,
    )

    def clean_amount(self) -> int:
        """Return the exact integer centavos compared against the frozen terms."""
        amount = self.cleaned_data["amount"]
        if not isinstance(amount, Decimal):  # pragma: no cover - field guarantees it
            message = "Informe um valor válido."
            raise ValidationError(message)
        return amount_in_centavos(amount)
