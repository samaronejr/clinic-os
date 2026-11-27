"""Request-wide denial must not give preliminary RLS lookups the final render lock."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from apps.ai import care_views
from apps.ai.care_coordination import care_bundle
from apps.consent.decision_fence import clinic_marker

from ai.test_care_final_fence import Page, page
from core.test_navigation import _post

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ("page",)
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("transport", ["native", "htmx"])
def test_command_lookup_precedes_render_fence(page: Page, transport: str) -> None:
    """Inspect the real lookup and formatter without intercepting any DB operation."""
    clinic = page.care.graph.clinic_a
    stages: list[tuple[str, bool]] = []

    def observe[**P, R](run: Callable[P, R], label: str) -> Callable[P, R]:
        def measured(*args: P.args, **kwargs: P.kwargs) -> R:
            result = run(*args, **kwargs)
            stages.append((label, clinic_marker(clinic, "default") is not None))
            return result

        return measured

    with (
        patch.object(care_views, "care_bundle", observe(care_bundle, "lookup")),
        patch.object(care_views, "_rows", observe(care_views._rows, "render")),
    ):
        response = _post(page.client, page.url, page.form)
    assert response.status_code == 200
    assert all(str(key.pk).encode() in response.content for key in page.keys)
    assert stages == [("lookup", False), ("render", True)]
