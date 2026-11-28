from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from ops.testing import kill_domain_client as client
from ops.testing import kill_domain_protocol as wire
from ops.testing.pidfd_command import Command, run_text

from infra.lifeline_close_control import CUTS, close_test_scope, exercise
from infra.lifeline_evidence import Family


@pytest.mark.parametrize("cut", CUTS)
@pytest.mark.parametrize("disposition", ["default", "ignore"])
def test_first_close_finishes_before_propagation(cut: str, disposition: str) -> None:
    exercise(cut, disposition, wire.CGROUP)


@pytest.mark.parametrize("disposition", ["default", "ignore"])
@pytest.mark.parametrize("cut", ["permit-cancel", "deadline"])
def test_portable_first_close_finishes_before_propagation(
    cut: str, disposition: str
) -> None:
    root = Path(__file__).resolve().parents[2]
    environment = os.environ | {
        "CLINIC_KEK_REQUIRE_CGROUP": "0",
        "PYTHONPATH": os.pathsep.join(map(str, (root, root / "tests"))),
    }
    result = run_text(
        (
            sys.executable,
            "-m",
            "infra.lifeline_close_control",
            cut,
            disposition,
            wire.NO_DELEGATION,
        ),
        Command(30, cwd=root, env=environment),
    )
    assert result.returncode == 0, result.stderr


def test_force_clock_sees_revoked_writer_and_first_error_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with close_test_scope() as scope:
        family = Family(scope, mode="leaf")
        family.start()
        proc = family.process
        first = KeyboardInterrupt("permit")
        second = RuntimeError("injected force deadline failure after revocation")
        real_clock = client._recovery_deadline
        cancel = proc._permit.cancel
        order: list[str] = []

        def cancellation() -> bool:
            if not order:
                order.append("cancel")
                raise first
            return cancel()

        def clock() -> float:
            assert proc._life is not None
            assert proc._life.closed, "recovery clock ran before revocation"
            order.append("clock")
            if order.count("clock") == 1:
                raise second
            return real_clock()

        monkeypatch.setattr(proc._permit, "cancel", cancellation)
        monkeypatch.setattr(client, "_recovery_deadline", clock)
        with pytest.raises(KeyboardInterrupt) as caught:
            proc.close()
        assert caught.value is first, "cleanup replaced the original interruption"
        assert order == ["cancel", "clock", "clock"], (
            "revocation did not precede both deadline samples"
        )
        assert proc._reaped.done()
        family.empty()
