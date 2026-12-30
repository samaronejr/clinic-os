"""Native explicit choices; consent is never preselected."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import forms
from django.core.exceptions import ValidationError
from django.utils.datastructures import MultiValueDict
from django.utils.translation import gettext_lazy as _

from apps.consent.models import ConsentPurpose, NoticeTopic, ParticipantKind
from apps.consent.services import MAX_TEXT
from apps.core.forms import PatientBoundField

if TYPE_CHECKING:
    from collections.abc import Mapping


def _choice(data: Mapping[str, object], name: str) -> bool | None:
    """None means malformed, never an instruction to record a refusal."""
    values = (
        data.getlist(name) if isinstance(data, MultiValueDict) else [data.get(name, "")]
    )
    if not values:
        return False
    if len(values) != 1:
        return None
    value = values[0]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.lower() in {"1", "true", "on"}:
            return True
        if value.lower() in {"", "0", "false", "off"}:
            return False
    return None


class _ChoiceCheckbox(forms.CheckboxInput):
    def value_from_datadict(
        self, data: Mapping[str, object], files: object, name: str
    ) -> bool:
        del files
        return _choice(data, name) is True


class _ExplicitChoiceForm(forms.Form):
    bound_field_class = PatientBoundField

    def clean(self) -> dict[str, object]:
        super().clean()
        for name, field in self.fields.items():
            if (
                isinstance(field.widget, _ChoiceCheckbox)
                and _choice(self.data, self.add_prefix(name)) is None
            ):
                self.add_error(
                    name, ValidationError(_("Enter a valid value."), code="invalid")
                )
        return self.cleaned_data


class AcceptanceForm(_ExplicitChoiceForm):
    """A session-bound displayed version and an explicit acceptance or refusal."""

    offer = forms.CharField(widget=forms.HiddenInput)
    purpose = forms.ChoiceField(
        choices=ConsentPurpose.choices, widget=forms.HiddenInput
    )
    accepted = forms.BooleanField(
        label=_("I have read this version and consent to this purpose."),
        required=False,
        widget=_ChoiceCheckbox,
    )


class TextForm(forms.Form):
    """Publish a new overlay without editing any prior accepted text."""

    purpose = forms.ChoiceField(label=_("Purpose"), choices=ConsentPurpose.choices)
    text = forms.CharField(
        label=_("Full text (pt-BR)"),
        strip=False,
        max_length=MAX_TEXT,
        widget=forms.Textarea(attrs={"rows": 10}),
    )


class NoticeForm(forms.Form):
    """Publish information independently of every consent decision."""

    topic = forms.ChoiceField(choices=NoticeTopic.choices, label=_("Notice topic"))
    text = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 10}),
        strip=False,
        max_length=MAX_TEXT,
        label=_("Notice text"),
    )


class DisclosureForm(_ExplicitChoiceForm):
    """A clinician attestation bound to one encounter, never a patient consent."""

    encounter_id = forms.UUIDField(label=_("Encounter"))
    informed = forms.BooleanField(
        required=False,
        label=_("I informed the patient about AI assistance."),
        widget=_ChoiceCheckbox,
    )
    refused = forms.BooleanField(
        required=False,
        label=_("The patient refused AI assistance."),
        widget=_ChoiceCheckbox,
    )


class ParticipantForm(forms.Form):
    """A non-patient voice notice without collecting or inventing an identity."""

    bound_field_class = PatientBoundField

    session_id = forms.UUIDField(label=_("Encounter"))
    participant_kind = forms.ChoiceField(
        choices=ParticipantKind.choices, label=_("Participant kind")
    )
