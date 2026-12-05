"""Run release pytest with a private base and exclusive full admission."""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from ops.testing.isolation_common import (
    MODE_PRIVATE,
    IsolationError,
    JsonObject,
    canonical_bytes,
    write_no_replace,
)
from ops.testing.kek_pytest_basetemp import REFUSE_AT, preflight, private_base

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


@dataclass(frozen=True, slots=True)
class Gate:
    """Bind a private receipt directory to one invocation and its reference."""

    receipts: Path
    reference: Path | None
    sha: str
    invocation: str
    full: bool

    def record(self, name: str, fields: JsonObject) -> None:
        """Write a non-overwriting SHA- and invocation-bound receipt."""
        data: JsonObject = {"sha": self.sha, "run_id": self.invocation, **fields}
        write_no_replace(self.receipts / name, canonical_bytes(data), mode=MODE_PRIVATE)

    def admit(self, base: Path, redis_root: Path) -> None:
        """Spend the one-shot admission only *after* the pathname preflight."""
        if self.reference is None:
            msg = "an independent collection is required for execution"
            raise IsolationError(msg)
        with self.reference.open(encoding="ascii") as nodes:
            budget = preflight(base, nodes, redis_root)
        self.record(
            "socket-base.json",
            {
                "base": os.fspath(base),
                "browser_bytes": budget.browser_bytes,
                "redis_bytes": budget.redis_bytes,
                "longest_bytes": budget.longest,
                "socket_cases": budget.socket_cases,
                "refuse_at": REFUSE_AT,
                "real_bind": True,
            },
        )
        if self.full:
            write_no_replace(
                self.receipts.parent / "full.started",
                f"{self.invocation}\n".encode("ascii"),
                mode=MODE_PRIVATE,
            )


def run(
    gate: Gate,
    arguments: Sequence[str],
    *,
    invoke: Callable[[list[str]], int] = pytest.main,
) -> int:
    """Own the lease even when a decision arm needs a cold, disposable interpreter."""
    if (
        bool(os.environ.get("PYTEST_ADDOPTS"))
        or any(arg.partition("=")[0] == "--basetemp" for arg in arguments)
        or not re.fullmatch("[0-9a-f]{40}", gate.sha)
        or not re.fullmatch("[0-9a-f]{32}", gate.invocation)
        or gate.full != (gate.receipts.name == "gate-sc5")
    ):
        msg = "ambiguous release pytest options or invocation"
        raise IsolationError(msg)
    redis_root = Path(os.environ["TMPDIR"])
    with private_base(redis_root, gate.invocation) as base:
        if gate.reference is None and "--collect-only" in arguments and not gate.full:
            gate.record("socket-base.json", {"base": os.fspath(base), "collect": True})
        else:
            gate.admit(base, redis_root)
        status = int(invoke([f"--basetemp={base}", *arguments]))
    if os.path.lexists(base.parent.parent):
        msg = "release pytest lease was not retired"
        raise IsolationError(msg)
    gate.record("socket-retired.json", {"removed": True, "pytest_exit": status})
    return status


def main(argv: Sequence[str]) -> int:
    """Separate harness options from pytest's verbatim argument list."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--full", action="store_true")
    if "--" not in argv:
        parser.error("missing -- before pytest arguments")
    separator = argv.index("--")
    cfg = parser.parse_args(argv[:separator])
    gate = Gate(
        cfg.receipts,
        cfg.reference,
        os.environ["R4I_SHA"],
        os.environ["INVOCATION_ID"],
        cfg.full,
    )
    return run(gate, argv[separator + 1 :])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
