"""Detect provider registration leaks independently of the refusal observer."""

from __future__ import annotations

import pytest
from apps.ai import adapters

_Providers = dict[str, adapters.ProviderProtocol]
_BEFORE: pytest.StashKey[tuple[_Providers, _Providers]] = pytest.StashKey()


def capture(item: pytest.Item) -> None:
    """Retain the initial registry and entry identities before fixtures run."""
    providers = adapters._PROVIDERS
    item.stash[_BEFORE] = (providers, providers.copy())


def check(item: pytest.Item, report: pytest.TestReport) -> None:
    """Report changes after fixture teardown without resetting the registry."""
    original, before = item.stash[_BEFORE]
    current = adapters._PROVIDERS
    changed = sorted(
        key
        for key in before.keys() | current.keys()
        if before.get(key) is not current.get(key)
    )
    if original is current and not changed:
        return
    details = [
        f"{key} ({type(before.get(key)).__name__} -> {type(current.get(key)).__name__})"
        for key in changed
    ]
    if original is not current:
        details.append("registry object replaced")
    message = f"{item.nodeid} leaked AI provider registrations: {', '.join(details)}"
    if report.failed:
        message = f"{report.longreprtext}\n{message}"
    report.outcome = "failed"
    report.longrepr = message
