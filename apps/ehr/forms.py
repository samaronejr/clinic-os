"""Bounded native forms; note text never enters URLs or browser storage."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import forms
from django.utils.translation import gettext, gettext_lazy

from apps.ehr.services import MAX_CONTENT, SOAP_FIELDS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from apps.ehr.models import ClinicalDocumentVersion


SECTION_LABELS = dict(
    zip(
        SOAP_FIELDS,
        (
            gettext_lazy("Subjective"),
            gettext_lazy("Objective"),
            gettext_lazy("Assessment"),
            gettext_lazy("Plan"),
        ),
        strict=True,
    )
)


class DraftForm(forms.Form):
    """Preserve the submitted revision and edits on every failed save."""

    version_id = forms.UUIDField(widget=forms.HiddenInput)
    revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(
        self, version: ClinicalDocumentVersion, data: Mapping[str, object] | None = None
    ) -> None:
        """Use the exact retained template's prompts, not its newest replacement."""
        super().__init__(
            data=data,
            initial={
                "version_id": version.pk,
                "revision": version.revision,
                **{field: getattr(version, field) for field in SOAP_FIELDS},
            },
        )
        for key, label in SECTION_LABELS.items():
            self.fields[key] = forms.CharField(
                label=label,
                required=False,
                strip=False,
                max_length=MAX_CONTENT,
                widget=forms.Textarea(attrs={"rows": 4, "autocomplete": "off"}),
                help_text=version.template.prompts.get(key, ""),
            )

    @classmethod
    def unfinished(cls, version: ClinicalDocumentVersion) -> DraftForm:
        """Show the saved note that cannot be finalized yet, at its first empty section.

        One sentence there names every empty section.
        """
        saved = version.soap
        form = cls(
            version, {"version_id": version.pk, "revision": version.revision, **saved}
        )
        empty = [field for field in SOAP_FIELDS if not saved[field].strip()]
        if empty:
            form.fields[empty[0]].widget.attrs["autofocus"] = True
            form.add_error(
                empty[0],
                gettext("Fill in before finalizing: %(sections)s.")
                % {"sections": ", ".join(str(SECTION_LABELS[key]) for key in empty)},
            )
        return form

    def content(self) -> dict[str, str]:
        """Return only the four SOAP fields after validation."""
        return {field: self.cleaned_data[field] for field in SOAP_FIELDS}


class AmendmentForm(forms.Form):
    """Bind the amendment base and its required reason to this POST body."""

    version_id = forms.UUIDField(widget=forms.HiddenInput)
    reason = forms.CharField(
        label="Motivo da retificação",
        max_length=255,
        widget=forms.Textarea(attrs={"rows": 2, "autocomplete": "off"}),
    )
