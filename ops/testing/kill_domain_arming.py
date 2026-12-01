"""Arm the native tripwire before a protected module or its dependencies execute."""

from __future__ import annotations

import sys
from importlib import import_module
from importlib.abc import MetaPathFinder
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import ModuleType

_PROTECTED: Final = frozenset(
    {
        "ops.testing.kill_domain_client",
        "ops.testing.pidfd_command",
        "ops.testing.renewal_runner",
        "ops.testing.ci_pytest",
        "ops.testing.ci_pytest_plugin",
        "ops.testing.kek_pytest_start",
    }
)


class _ArmOnEntry(MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> None:
        del path, target
        if fullname in _PROTECTED:
            import_module("ops.testing.kill_domain_native_policy").install()
        # An observer, never a loader. Let the ordinary import machinery proceed.


_FINDER: Final = _ArmOnEntry()


def watch_protected_roots() -> None:
    """Register a pre-body observer; do not arm merely by importing this package."""
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)
