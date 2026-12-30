"""Widget attributes for forms that can show a different patient at the same URL."""

from django import forms


class PatientBoundField(forms.BoundField):
    """Apply at render time, including dynamic choices and replaced widgets."""

    def build_widget_attrs(
        self, attrs: dict[str, str | bool], widget: forms.Widget | None = None
    ) -> dict[str, str | bool]:
        """Firefox checks the control itself; WebKit also needs the form attribute."""
        result = super().build_widget_attrs(attrs, widget)
        result["autocomplete"] = "off"
        return result
