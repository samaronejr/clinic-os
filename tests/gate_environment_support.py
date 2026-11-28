"""Snapshot fixture for modules that embed process-owning CI entry points."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator


_BEFORE = pytest.StashKey[dict[str, str]]()


@pytest.fixture
def unchanged_process_environment() -> None:
    """Enable the invariant for every test in a module via ``usefixtures``."""


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Function) -> None:
    if "unchanged_process_environment" in item.fixturenames:
        item.stash[_BEFORE] = dict(os.environ)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, object, object]:
    # Compare after all fixtures, including a shared monkeypatch, unwind.
    status = yield
    before = item.stash.get(_BEFORE, None)
    if before is None:
        return status
    after = dict(os.environ)
    changed = sorted(
        key
        for key in before.keys() | after.keys()
        if key != "PYTEST_CURRENT_TEST" and before.get(key) != after.get(key)
    )
    assert not changed, f"test leaked process environment keys: {', '.join(changed)}"
    return status
