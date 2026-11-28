"""Cold-role probe; uses safe audit notifications, never resolves a native symbol."""

from __future__ import annotations

import builtins
import importlib
import json
import multiprocessing
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
PROTECTED = (
    "ops.testing.kill_domain_client",
    "ops.testing.pidfd_command",
    "ops.testing.renewal_runner",
    "ops.testing.ci_pytest",
    "ops.testing.ci_pytest_plugin",
    "ops.testing.kek_pytest_start",
)
NEUTRAL = (
    "ops.testing.runtime_paths",
    "ops.testing.isolation_common",
    "ops.perf.ai_load",
    "ops.perf.run",
)


def notifications(events: list[str]) -> list[str]:
    denied = []
    for event in events:
        try:
            sys.audit(event, None)
        except ImportError:
            denied.append(event)
    return denied


def observe(module: str, *, warm: bool) -> dict[str, object]:
    sys.path.insert(0, str(ROOT))
    data = json.loads((ROOT / "tests/fixtures/kek-native-refusals.json").read_bytes())
    events = data["audit_events"]
    native = data["module"]
    assert native not in sys.modules
    before = builtins.__import__
    if module in NEUTRAL:
        importlib.import_module(module)
        assert builtins.__import__ is before, "neutral import armed native tripwire"
        assert notifications(events) == []
        count = multiprocessing.get_context("fork").Value("i", 0)
        counts = multiprocessing.get_context("spawn").Array("q", [0, 0])
        with count.get_lock():
            count.value += 1
        with counts.get_lock():
            counts[1] += 1
        return {"value": count.value, "array": counts[:]}
    assert module in PROTECTED
    if warm:
        for name in data["first_party_imports"]:
            importlib.import_module(name)
    before_body = []

    class Observe:
        def find_spec(
            self,
            fullname: str,
            path: Sequence[str] | None,
            target: ModuleType | None = None,
        ) -> None:
            if fullname == module:
                before_body.extend(notifications(events))

    sys.meta_path.insert(0, Observe())
    importlib.import_module(module)
    denied = []
    for name in data["first_party_imports"]:
        try:
            importlib.import_module(name)
        except ImportError:
            denied.append(name)
    return {
        "before_body": before_body,
        "after_body": notifications(events),
        "refused": denied,
        "facade_loaded": native in sys.modules,
    }


if __name__ == "__main__":
    json.dump(observe(sys.argv[1], warm=sys.argv[2] == "warm"), sys.stdout)
