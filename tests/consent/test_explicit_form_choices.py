"""Consent uses the posted checkbox value, not its nonempty-string truthiness."""

from uuid import uuid4

import pytest
from apps.consent.forms import AcceptanceForm, DisclosureForm
from django.http import QueryDict


def _bound(field: str, values: tuple[str, ...]) -> AcceptanceForm | DisclosureForm:
    data = QueryDict("", mutable=True)
    if field == "accepted":
        data.update({"offer": "synthetic-offer", "purpose": "ai_assistance"})
        data.setlist(field, list(values))
        return AcceptanceForm(data)
    data["disclosure-encounter_id"] = str(uuid4())
    data.setlist("disclosure-" + field, list(values))
    return DisclosureForm(data, prefix="disclosure")


@pytest.mark.parametrize("field", ["accepted", "informed", "refused"])
@pytest.mark.parametrize(
    ("wire", "expected"),
    [
        (None, False),
        ("", False),
        ("false", False),
        ("0", False),
        ("1", True),
        ("true", True),
        ("on", True),
    ],
)
def test_only_explicit_true_authorizes(
    field: str, wire: str | None, *, expected: bool
) -> None:
    form = _bound(field, () if wire is None else (wire,))
    assert form.is_valid()
    assert form.cleaned_data[field] is expected
    assert (" checked" in str(form[field])) is expected


@pytest.mark.parametrize("field", ["accepted", "informed", "refused"])
@pytest.mark.parametrize("values", [("not-a-choice",), ("1", "0"), ("0", "1")])
def test_ambiguous_or_unrecognized_choice_never_reaches_writer(
    field: str, values: tuple[str, ...]
) -> None:
    form = _bound(field, values)
    assert not form.is_valid()
    assert form.has_error(field, "invalid")
    assert field not in form.cleaned_data
