from __future__ import annotations

import errno
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest
from ops.testing import browser_server_supervisor as browser
from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_client import Process
from ops.testing.pidfd_command import Command, run_text

from infra.lifeline_evidence import Family
from infra.lifeline_stop_control import exercise


@pytest.mark.parametrize("mode", ["cooperative", "resistant", "gated", "undeclared"])
@pytest.mark.parametrize("delegated", [True, False], ids=["delegated", "portable"])
def test_stop_contract_both_modes(tmp_path: Path, mode: str, delegated: bool) -> None:
    log = tmp_path / "child.log"
    if delegated:
        exercise(mode, log, wire.CGROUP)
        return
    root = Path(__file__).resolve().parents[2]
    # Real bubblewrap read-only sysfs, not a mocked absence of a cgroup.
    env = os.environ | {
        "CLINIC_KEK_REQUIRE_CGROUP": "0",
        "PYTHONPATH": os.pathsep.join(map(str, (root, root / "tests"))),
    }
    result = run_text(
        (sys.executable, "-m", "infra.lifeline_stop_control", mode, str(log)),
        Command(25, cwd=root, env=env),
    )
    assert result.returncode == 0, result.stderr


def test_grace_is_absolute_then_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    now = [100.0]
    proc = Process()
    proc._stoppable = proc._admitted = True
    proc.pid = 100
    proc._until = 200
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    original = proc.request_stop

    def stop() -> None:
        original()
        calls.append("stop")

    def wait(until: float) -> bool:
        assert until == 110.0
        calls.append("wait")
        now[0] = until
        return False

    monkeypatch.setattr(proc, "request_stop", stop)
    monkeypatch.setattr(proc, "exited", wait)
    monkeypatch.setattr(proc, "_revoke", lambda: calls.append("eof"))
    original()
    now[0] += 9
    proc.close(grace=10)
    proc.close(grace=10)
    assert calls == ["stop", "wait", "eof"]


def test_browser_passes_the_configured_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = Process()
    observed: list[float] = []

    def close(*, grace: float = 0.0) -> None:
        observed.append(grace)

    monkeypatch.setattr(proc, "close", close)
    monkeypatch.setattr(browser, "TERMINATION_GRACE_SECONDS", 17)
    master = browser.SupervisedMaster(proc)
    master.terminate()
    master.terminate()
    assert observed == [17]


@pytest.mark.parametrize("phase", ["before-ready", "before-born"])
def test_unsupported_group_signal_is_named_and_never_admitted(
    phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = Process()
    proc.mode = wire.CGROUP
    monkeypatch.setattr(
        proc, "_read", lambda _until: (wire.REFUSED, errno.EOPNOTSUPP, 0)
    )
    if phase == "before-ready":
        with pytest.raises(RuntimeError, match=r"requires Linux 6\.9"):
            proc._accept_ready(time.monotonic(), required=True)
    else:
        with pytest.raises(RuntimeError, match=r"requires Linux 6\.9"):
            proc._accept_birth(time.monotonic())
    assert proc.pid < 0
    assert proc._terminal == (wire.REFUSED, errno.EOPNOTSUPP, 0)


def _inject_undeclared_stop(job: Family) -> None:
    job.start()
    fd = job.process._life
    assert fd is not None
    fd.write(wire.STOP)  # Invalid wire input to this owned, non-stoppable leaf.
    with pytest.raises(wire.NotConfirmedEmpty, match="refused"):
        job.process.wait(job.until)
    job.empty()
    assert job.process._reaped.done()


def test_launcher_rejects_an_undeclared_stop() -> None:
    stack = ExitStack()
    job = Family(stack, mode="leaf")
    try:
        _inject_undeclared_stop(job)
    finally:
        with pytest.raises(wire.NotConfirmedEmpty, match="refused"):
            stack.close()
    assert job.process._closed
