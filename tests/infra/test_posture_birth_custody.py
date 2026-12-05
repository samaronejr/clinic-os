"""Interrupted byte-only admissions: verify FD identity, no payload and no survivor."""

from __future__ import annotations

import os
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_client import Process

from infra import test_posture_group_identity as orphan_driver
from infra.lifeline_evidence import Family, descriptors
from infra.owned_family_witness import SupervisorPair

if TYPE_CHECKING:
    from ops.testing.pidfd_command import Command


@pytest.mark.parametrize("variant", ["eof", "malformed", "unreadable", "silent-live"])
def test_interrupted_outer_without_usable_receipt_is_already_reaped(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, variant: str
) -> None:
    before = descriptors()
    owned_number: list[int] = []
    pairs: list[SupervisorPair] = []
    foreign = []

    def numeric(pid: int, sig: int) -> None:
        foreign.append((pid, sig))
        pytest.fail("numeric cleanup was attempted")

    monkeypatch.setattr(os, "kill", numeric)
    monkeypatch.setattr(os, "killpg", numeric)
    with ExitStack() as owned:
        job = Family(owned, mode="leaf")
        read = Process._read

        def interrupt(proc: Process, until: float) -> tuple[bytes, int, int]:
            record = read(proc, until)
            if not owned_number:
                kind, mode, launcher = record
                assert (kind, mode) == (wire.READY, 1)
                pairs.append(SupervisorPair.pin(launcher, owned))
                owned_number.append(launcher)
                if variant == "eof":
                    return b"", 0, 0
                if variant == "malformed":
                    return b"?", -1, launcher
                if variant == "unreadable":
                    message = "unreadable admission bytes"
                    raise OSError(message)
                assert Path(f"/proc/{launcher}").exists()
                message = "interrupted live launcher"
                raise InterruptedError(message)
            return record

        monkeypatch.setattr(Process, "_read", interrupt)
        with pytest.raises((wire.NotConfirmedEmpty, OSError)):
            job.start()
        # This EOF is independent of the launcher record: a payload would
        # have first written R. The gate supervisor was observed alive above.
        (pair,) = pairs
        already_reaped = pair.both_reaped()
        assert already_reaped
        job.empty()
        pair.verify()
        request.node.user_properties.append(
            (
                "birth-custody",
                {
                    "variant": variant,
                    "already_reaped": already_reaped,
                    "foreign_signals": len(foreign),
                    "payload_admitted": False,
                    "delegated": True,
                },
            )
        )
        assert foreign == []
    assert descriptors() == before


def test_orphan_driver_timeout_uses_handle_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    numeric: list[float] = []
    stable: list[float] = []

    def legacy(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeout = kwargs.get("timeout")
        if isinstance(timeout, (int, float)):
            numeric.append(timeout)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def owned(
        argv: list[str], options: Command, *, check: bool
    ) -> subprocess.CompletedProcess[str]:
        assert check
        stable.append(options.timeout)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", legacy)
    monkeypatch.setattr(orphan_driver, "run_text", owned, raising=False)

    def no_birth(*_args: object, **_kwargs: object) -> None:
        pytest.fail("routing-only test attempted a real family birth")

    monkeypatch.setattr(Process, "start", no_birth)
    orphan_driver.run_orphan()
    assert numeric == []
    assert stable == [12]
