"""Interrupt the owner's lifecycle, not the internals of a particular native call."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import pytest
from ops.testing import kill_domain_client as client
from ops.testing import kill_domain_protocol as wire
from ops.testing.pidfd_command import Command, run_text

from infra.lifeline_evidence import Family, descriptors
from infra.test_posture_group_identity import run_orphan

CUTS = (
    "before-birth",
    "after-launcher-birth",
    "after-admission",
    "mid-wait",
    "inside-close",
)


@pytest.mark.parametrize("cut", CUTS)
@pytest.mark.parametrize(
    "disposition", [signal.SIG_DFL, signal.SIG_IGN], ids=["default", "ignore"]
)
def test_owner_cutpoints_preserve_fds_and_live_witness(
    cut: str,
    disposition: signal.Handlers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = descriptors()
    saved = signal.signal(signal.SIGCHLD, disposition)
    try:
        with ExitStack() as owned:
            family = Family(owned)
            observed: list[str] = []
            seen = []
            receive = client.Process._read

            def interrupted(
                proc: client.Process, until: float
            ) -> tuple[bytes, int, int]:
                record = receive(proc, until)
                if record[0] == wire.READY:
                    seen.append(record[2])
                if not observed and (
                    (cut == "after-launcher-birth" and record[0] == wire.READY)
                    or (cut == "after-admission" and record[0] == wire.BORN)
                    or (cut == "inside-close" and record[0] == wire.EMPTY)
                ):
                    observed.append(cut)
                    raise InterruptedError(cut)
                return record

            monkeypatch.setattr(client.Process, "_read", interrupted)

            def exercise() -> None:
                try:
                    if cut == "before-birth":
                        observed.append(cut)
                        raise InterruptedError(cut)
                    family.start()
                    if cut == "mid-wait":
                        assert not family.process.exited(time.monotonic())
                        observed.append(cut)
                        raise InterruptedError(cut)
                finally:
                    family.process.close()

            with pytest.raises((InterruptedError, wire.NotConfirmedEmpty)):
                exercise()
            family.write_end.close()
            assert wire.readable(family.reader.fileno(), time.monotonic() + 5)
            data = family.reader.read()
            assert data in (b"", b"R")
            if cut in ("before-birth", "after-launcher-birth"):
                assert data == b""
            assert observed == [cut]
            assert all(not Path(f"/proc/{pid}").exists() for pid in seen)
            assert signal.getsignal(signal.SIGCHLD) == disposition
            if cut == "inside-close":
                with pytest.raises(wire.NotConfirmedEmpty, match="not confirmed empty"):
                    owned.close()
        assert descriptors() == before
    finally:
        signal.signal(signal.SIGCHLD, saved)


def test_outer_driver_deadline_reaps_live_inner_separate_session() -> None:
    # The readiness byte is written *after* setsid; do not infer liveness
    # from a delay or merely check which Python function the driver selected.
    with ExitStack() as owned, ThreadPoolExecutor(max_workers=1) as pool:
        read, write = Family.pipe(owned)
        result = pool.submit(run_orphan, timeout=2, witness=write.fileno())
        until = time.monotonic() + 6
        assert wire.readable(read.fileno(), until)
        assert read.read(1) == b"R"
        write.close()
        assert not wire.readable(read.fileno(), time.monotonic())
        with pytest.raises(subprocess.TimeoutExpired):
            result.result(timeout=6)
        assert wire.readable(read.fileno(), until)
        assert read.read(1) == b""


def test_no_manager_ipc_or_writable_cgroup_is_given_to_workload() -> None:
    program = (
        "import os,pathlib;P=pathlib.Path;"
        "assert not os.access('/sys/fs/cgroup/cgroup.procs',os.W_OK);"
        "assert not P('/run/docker.sock').exists();"
        "assert not list(P('/run').rglob('bus'));"
        "assert not list(P('/run').rglob('private'));"
        "print('private')"
    )
    assert (
        run_text(
            (sys.executable, "-I", "-S", "-c", program), Command(5), check=True
        ).stdout
        == "private\n"
    )


def test_missing_delegation_is_named_before_workload_admission(tmp_path: Path) -> None:
    marker = tmp_path / "not-admitted"
    program = (
        "import os,sys; from ops.testing.pidfd_command import Command,run_text\n"
        "assert os.environ['CLINIC_KEK_REQUIRE_CGROUP']=='1'\n"
        "try:run_text(('/usr/bin/touch',sys.argv[1]),Command(5))\n"
        "except RuntimeError as e:\n"
        " assert str(e)=='no-delegated-cgroup-v2',type(e).__name__\n"
        "else:raise AssertionError('missing delegation admitted work')\n"
    )
    root = Path(__file__).resolve().parents[2]
    run_text(
        (sys.executable, "-c", program, str(marker)),
        Command(
            8,
            cwd=root,
            env=os.environ
            | {"PYTHONPATH": str(root), "CLINIC_KEK_REQUIRE_CGROUP": "1"},
        ),
        check=True,
    )
    assert not marker.exists()


def test_manager_control_fd_cannot_be_inherited_by_a_workload(tmp_path: Path) -> None:
    marker = tmp_path / "bad-handoff"
    before = descriptors()
    relative = (
        Path("/proc/self/cgroup").read_text().strip().removeprefix("0::").lstrip("/")
    )
    control = Path("/sys/fs/cgroup") / relative / "cgroup.events"
    with control.open("rb") as handle, pytest.raises(wire.NotConfirmedEmpty):
        run_text(
            ("/usr/bin/touch", str(marker)), Command(5, pass_fds=(handle.fileno(),))
        )
    assert not marker.exists()
    assert descriptors() == before
