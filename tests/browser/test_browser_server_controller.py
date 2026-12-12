from __future__ import annotations

import contextlib
import errno
import http.client
import os
import signal
import socket
import subprocess
from contextlib import ExitStack
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from ops.testing import browser_server_controller as controller
from ops.testing import browser_server_supervisor as supervisor

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from ops.testing.kill_domain_client import Process


@pytest.fixture
def caller_mask() -> Iterator[set[int | signal.Signals]]:
    original = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    expected = (original | {signal.SIGUSR1}) - {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_SETMASK, expected)
    try:
        yield expected
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, original)


@pytest.mark.parametrize("readiness_expires", [False, True], ids=["ready", "timeout"])
def test_controller_keeps_port_bound_through_gunicorn_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_mask: set[int | signal.Signals],
    *,
    readiness_expires: bool,
) -> None:
    for name in controller.REQUIRED_ENVIRONMENT:
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setenv("CLINIC_BROWSER_EVIDENCE_ROOT", str(tmp_path))
    with ExitStack() as server:
        read_fd, write_fd = os.pipe()
        server.callback(os.close, write_fd)
        server.callback(os.close, read_fd)
        started: list[Process] = []
        ports: list[int] = []
        wait_until_ready = controller.wait_until_ready

        def spawn(
            argv: list[str],
            environment: dict[str, str],
            log: Path,
            *,
            owner: list[supervisor.SupervisedMaster],
            pass_fds: tuple[int, ...] = (),
        ) -> supervisor.SupervisedMaster:
            bind = argv[argv.index("--bind") + 1]
            (fd,) = pass_fds
            assert bind == f"fd://{fd}"
            with socket.fromfd(fd, socket.AF_INET, socket.SOCK_STREAM) as listener:
                assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                address = listener.getsockname()
            with (
                socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor,
                pytest.raises(OSError, match=r"\[Errno 98\]") as raised,
            ):
                competitor.bind(address)
            assert raised.value.errno == errno.EADDRINUSE
            # Only replace Gunicorn. Use the real supervisor and a pipe-blocked
            # child that keeps the listener after the controller closes its copy.
            master = supervisor.start_master(
                ["/usr/bin/cat", f"/proc/self/fd/{read_fd}"],
                environment,
                log,
                owner=owner,
                pass_fds=(*pass_fds, read_fd),
            )
            started.append(master.process)
            server.callback(master.process.close)
            return master

        def ready(port: int, *args: object) -> None:
            assert len(started) == 1
            assert started[0].poll() is None
            ports.append(port)
            with (
                socket.socket(socket.AF_INET, socket.SOCK_STREAM) as competitor,
                pytest.raises(OSError, match=r"\[Errno 98\]") as raised,
            ):
                competitor.bind((controller.HOST, port))
            assert raised.value.errno == errno.EADDRINUSE
            if readiness_expires:
                # Take the real deadline failure without a wall-clock wait.
                wait_until_ready(port, tmp_path / "server.log", started[0])

        monkeypatch.setattr(controller, "start_master", spawn)
        monkeypatch.setattr(controller, "wait_until_ready", ready)
        suites: list[str] = []

        def build(suite_id: str, _base_url: str) -> type[dict[str, bytes]]:
            suites.append(suite_id)
            return dict

        monkeypatch.setattr(controller, "build_suite", build)
        monkeypatch.setattr(controller, "export_artifacts", lambda *_: {})

        expected = (
            pytest.raises(
                controller.BrowserServerError, match="readiness never reached"
            )
            if readiness_expires
            else contextlib.nullcontext()
        )
        if readiness_expires:
            monkeypatch.setattr(controller, "READY_TIMEOUT_SECONDS", 0)
        with expected:
            assert controller.run_suite("patient", ["patient"]) == os.EX_OK
        assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == caller_mask
        assert suites == ([] if readiness_expires else ["patient"])
        assert started[0].returncode is not None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((controller.HOST, ports[0]))


def test_readiness_rejects_a_dead_master_before_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock(spec=subprocess.Popen)
    process.poll.return_value = 3
    server_log = tmp_path / "server.log"
    server_log.write_text("synthetic boot error", encoding="utf-8")
    probe = Mock()
    monkeypatch.setattr(http.client, "HTTPConnection", probe)

    with pytest.raises(
        controller.BrowserServerError,
        match=r"server exited with status 3.*synthetic boot error",
    ):
        controller.wait_until_ready(58419, server_log, process)

    probe.assert_not_called()
