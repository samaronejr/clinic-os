"""Keep comms task publications local to the test that commits them."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import UUID

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def operation_publications() -> Iterator[list[UUID]]:
    """Record on-commit dispatch without publishing to the shared broker."""
    operations: list[UUID] = []

    def publish(*, kwargs: dict[str, str]) -> None:
        operations.append(UUID(kwargs["operation_id"]))

    with patch("apps.comms.tasks.execute_operation.apply_async", new=publish):
        yield operations
