"""Lifeline contract: independently witness every descendant and caller descriptor."""

from __future__ import annotations

import importlib
import json
import os
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest
from ops.testing import browser_server_supervisor as browser
from ops.testing import kill_domain_client as client
from ops.testing import kill_domain_protocol as wire

from infra.lifeline_evidence import Family, descriptors


def test_lifeline_eof_reaps_a_live_separate_session() -> None:
    baseline = descriptors()
    with ExitStack() as owned:
        job = Family(owned)
        job.start()
        job.process.close()
        job.empty()
        assert job.process.returncode == -signal.SIGKILL
    assert descriptors() == baseline


def test_launcher_sigkill_is_not_success_and_recovers_the_whole_cgroup() -> None:
    baseline = descriptors()
    with ExitStack() as owned:
        job = Family(owned)
        job.start()
        job.remove_launcher()
        with pytest.raises(wire.LauncherLost, match="recovery confirmed empty"):
            job.process.wait(job.until)
        job.empty()
    assert descriptors() == baseline


def test_supervisor_sigkill_with_live_setsid_grandchild_is_contained() -> None:
    baseline = descriptors()
    with ExitStack() as owned:
        job = Family(owned, mode="leader-killed")
        job.start()
        job.release.write(b"G")
        assert job.process.wait(job.until) in (-signal.SIGKILL, 128 + signal.SIGKILL)
        job.empty()
    assert descriptors() == baseline


@pytest.mark.parametrize(
    "prior", [signal.SIG_DFL, signal.SIG_IGN], ids=["default", "ignored"]
)
def test_foreign_child_is_never_signalled_or_reaped(prior: signal.Handlers) -> None:
    saved = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    try:
        with ExitStack() as owned:
            child_gate, release = Family.pipe(owned)
            child = os.posix_spawn(
                "/usr/bin/cat",
                ("/usr/bin/cat",),
                os.environ,
                file_actions=[(os.POSIX_SPAWN_DUP2, child_gate.fileno(), 0)],
            )
            try:
                signal.signal(signal.SIGCHLD, prior)
                first = descriptors()
                with ExitStack() as work:
                    job = Family(work)
                    job.start()
                    job.process.close()
                    job.empty()
                assert descriptors() == first
                assert signal.getsignal(signal.SIGCHLD) == prior
                assert os.waitpid(child, os.WNOHANG) == (0, 0)
            finally:
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                release.close()
                assert os.waitpid(child, 0) == (child, 0)
    finally:
        signal.signal(signal.SIGCHLD, saved)


def test_native_launcher_refuses_import_before_loading_native_objects() -> None:
    with pytest.raises(ImportError, match="isolated executable"):
        importlib.import_module("ops.testing.kill_domain_launcher")
    assert "ops.testing.kill_domain_launcher" not in sys.modules


def test_ordinary_test_cannot_import_or_resolve_native_symbols() -> None:
    # The import must be refused even if a compiled dependency loaded the
    # Python facade earlier. Audit notifications exercise no actual symbol.
    vectors = json.loads(
        (
            Path(__file__).resolve().parents[1] / "fixtures/kek-native-refusals.json"
        ).read_bytes()
    )
    for name in vectors["first_party_imports"]:
        with pytest.raises(ImportError, match="native access refused"):
            importlib.import_module(name)
    for event in vectors["audit_events"]:
        with pytest.raises(ImportError, match="native access refused"):
            sys.audit(event, None)
    # A legitimate dependency may already have imported the facade. In that
    # case the real loader must still refuse *before* looking up this absent
    # file. No guard state, real native library, or native symbol is touched.
    facade = sys.modules.get(vectors["module"])
    if facade is not None:
        with pytest.raises(ImportError, match="native access refused"):
            facade.CDLL(vectors["unloadable_library"])


def test_unconfirmed_launcher_eof_is_never_an_empty_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = tmp_path / "stub.py"
    stub.write_text(
        "import os,sys,struct\n"
        "life,status=int(sys.argv[1]),int(sys.argv[2]);"
        "os.write(status,struct.pack('!cii',b'R',1,os.getpid()));"
        "assert os.read(life,1)==b'G';"
        "os.write(status,struct.pack('!cii',b'B',os.getpid(),os.getpid()));"
        "assert os.read(life,1)==b'';"
        "os.write(int(sys.argv[-2]),b'I');"
        "os.read(int(sys.argv[-1]),1)\n"
    )
    monkeypatch.setattr(client, "LAUNCHER", stub)
    baseline = descriptors()
    with ExitStack() as owned:
        job = Family(owned)
        job.process.start(job.plan)
        job.write_end.close()
        assert job.process.poll() is None
        monkeypatch.setattr(wire, "RECOVERY_SECONDS", 0.25)
        try:
            with pytest.raises(wire.NotConfirmedEmpty):
                job.process.close()
            assert wire.readable(job.reader.fileno(), time.monotonic() + 1)
            assert job.reader.read(1) == b"I"
            assert job.process.returncode is None
        finally:
            job.release.write(b"G")
            job.empty()
            assert job.process._reaped.result(timeout=2) == 0
            with pytest.raises(wire.NotConfirmedEmpty):
                owned.close()
    assert descriptors() == baseline


@pytest.mark.parametrize("mode", ["exit", "sigkill", "stop-exit"])
def test_owner_death_without_finally_closes_the_lifeline(mode: str) -> None:
    root = Path(__file__).resolve().parents[2]
    with ExitStack() as owned:
        ready, notify = Family.pipe(owned)
        observed, witness = Family.pipe(owned)
        gate, release = Family.pipe(owned)
        del release
        loss, allow_loss = Family.pipe(owned)
        ends = (notify.fileno(), witness.fileno(), gate.fileno(), loss.fileno())
        argv = (
            sys.executable,
            "-m",
            "infra.lifeline_owner_exit",
            mode,
            *map(str, ends),
        )
        pid = os.posix_spawn(
            sys.executable,
            argv,
            os.environ
            | {"PYTHONPATH": os.pathsep.join(map(str, (root / "tests", root)))},
            file_actions=[(os.POSIX_SPAWN_DUP2, fd, fd) for fd in ends],
        )
        for stream in (notify, witness, gate, loss):
            stream.close()
        until = time.monotonic() + 8
        assert wire.readable(ready.fileno(), until)
        assert ready.read(1) == b"B"
        assert wire.readable(observed.fileno(), until)
        if mode == "stop-exit":
            assert bytes(sorted(observed.read(1) + observed.read(1))) == b"mw"
        else:
            assert observed.read(1) == b"R"
        allow_loss.write(b"G")
        if mode == "stop-exit":
            assert wire.readable(observed.fileno(), until)
            assert bytes(sorted(observed.read(1) + observed.read(1))) == b"MW"
            allow_loss.write(b"X")  # Owner exits without close, grace or force.
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == (
            -signal.SIGKILL if mode == "sigkill" else 31
        )
        assert wire.readable(observed.fileno(), until), (
            "owner loss did not close the workload witness"
        )
        while observed.read(1):
            assert wire.readable(observed.fileno(), until)


def test_persistent_owner_pin_failure_cannot_leave_a_master(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def unavailable(_pid: int, _flags: int = 0) -> int:
        message = "injected persistent pidfd pin failure"
        raise OSError(message)

    baseline = descriptors()
    monkeypatch.setattr(os, "pidfd_open", unavailable)
    with ExitStack() as stack:
        family = Family(stack, mode="leaf")
        owner: list[browser.SupervisedMaster] = []
        master = browser.start_master(
            list(family.plan.argv),
            {},
            tmp_path / "inert.log",
            owner=owner,
            pass_fds=family.plan.pass_fds,
        )
        stack.callback(master.terminate)
        family.write_end.close()
        family.gate.close()
        assert owner == [master]
        assert wire.readable(family.reader.fileno(), family.until)
        assert family.reader.read(1) == b"R"
        master.terminate()
        family.empty()
        assert master.process.poll() is not None
    assert descriptors() == baseline
