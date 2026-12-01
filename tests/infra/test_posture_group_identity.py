"""The kernel model recycles an ID deterministically; no OS signal is issued."""

from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from ops.testing.pidfd_command import Command, run_text

from infra.lifeline_evidence import Family
from infra.owned_family_witness import FamilyWitness, foreign_children

if TYPE_CHECKING:
    import pytest


def test_recycled_group_never_receives_an_owned_cleanup_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released, reused = Event(), Event()
    foreign_signals: list[int] = []

    def numeric(_pid: int, sig: int) -> None:
        foreign_signals.append(sig)

    def allocate_foreign() -> None:
        assert released.wait(timeout=3)
        reused.set()

    monkeypatch.setattr(os, "kill", numeric)
    monkeypatch.setattr(os, "killpg", numeric)
    with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as owned:
        family = Family(owned, mode="leaf")
        family.start()
        allocation = pool.submit(allocate_foreign)
        family.release.write(b"G")
        assert family.process.wait(family.until) == 0
        released.set()
        assert reused.wait(timeout=3)
        # The observer number now denotes the synthetic foreign job. Cleanup
        # must ignore it, including for a signal-0 liveness probe.
        family.process.pid = 41
        family.process.close()
        family.empty()
        allocation.result(timeout=3)
    assert foreign_signals == []


def _real_orphan() -> None:
    with foreign_children(), ExitStack() as owned:
        family = Family(owned, mode="leader-first")
        family.start()
        witness = FamilyWitness.pin(family.process, owned)
        assert family.process.returncode is None
        family.release.write(b"G")
        before_cut = (
            family.process.exited(family.until) and time.monotonic() < family.until
        )
        assert before_cut, "sole reader did not release the leader"
        assert family.process.wait(family.until) == 0
        witness.verify(family)


def run_orphan(*, timeout: float = 12, witness: int | None = None) -> None:
    root = Path(__file__).resolve().parents[2]
    # Exercise the historical 12-second outer driver, with a real nested
    # session. Its separate successful-leader oracle uses the same launcher.
    run_text(
        (
            sys.executable,
            "-I",
            "-S",
            str(Path(__file__).with_name("lifeline_orphan_driver.py")),
            *(() if witness is None else (str(witness),)),
        ),
        Command(
            timeout,
            cwd=root,
            env=os.environ
            | {"PYTHONPATH": os.pathsep.join(map(str, (root / "tests", root)))},
            pass_fds=() if witness is None else (witness,),
        ),
        check=True,
    )


def test_successful_leader_with_surviving_owned_child_is_reaped() -> None:
    run_orphan()
    _real_orphan()
